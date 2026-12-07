# Thực thi các dịch vụ nghiệp vụ Kho hàng: trừ kho tự động khi bán hàng POS, xác nhận nhập kho bình quân gia quyền, xuất tách Thùng -> Hộp chờ bán và kiểm kê cân đối kho.
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from audit.models import ActivityLog, log_activity
from catalog.models import Ingredient

from .conversions import convert_recipe_to_prep_qty, convert_recipe_to_stock_qty
from .models import (
    Recipe, RecipeItem, StockReceipt, StockReceiptItem, StockTransaction,
    StockIssue, StockIssueItem, StockAdjustment, StockAdjustmentItem
)


def _resolve_bill_label(reference_id, invoice_code=None):
    if not invoice_code and reference_id:
        try:
            from sales.models import Invoice
            invoice_code = Invoice.objects.filter(order_id=reference_id).values_list('invoice_code', flat=True).first()
        except Exception:
            invoice_code = None
    return f'HĐ #{invoice_code}' if invoice_code else f'đơn #{reference_id}'


@transaction.atomic
def deduct_for_sale(order_items, user, reference_id, invoice_code=None):
    # Hàm này dùng để: Tự động quét định lượng (BOM), áp dụng quy đổi đơn vị (UoM Conversion) và ưu tiên trừ vào lượng hàng đã tách chờ bán tại Quầy/Bếp (prep_stock), nếu thiếu mới trừ tiếp vào Kho tổng (current_stock). (Input: order_items, user, reference_id; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    required = {}
    for order_item in order_items:
        recipe_items = RecipeItem.objects.filter(
            recipe__product_id=order_item.product_id,
            recipe__is_active=True,
        ).select_related('ingredient')
        for recipe_item in recipe_items:
            stock_unit_qty = convert_recipe_to_stock_qty(
                recipe_item.ingredient,
                recipe_item.quantity,
                recipe_item.unit
            )
            prep_unit_qty = convert_recipe_to_prep_qty(
                recipe_item.ingredient,
                recipe_item.quantity,
                recipe_item.unit
            )
            order_qty = Decimal(str(order_item.quantity))
            entry = required.setdefault(recipe_item.ingredient_id, {
                'ingredient': recipe_item.ingredient,
                'quantity': Decimal('0'),
                'prep_quantity': Decimal('0'),
            })
            entry['quantity'] += stock_unit_qty * order_qty
            entry['prep_quantity'] += prep_unit_qty * order_qty

    if not required:
        return []

    ingredient_ids = list(required)
    locked = {
        ingredient.pk: ingredient
        for ingredient in Ingredient.objects.select_for_update().filter(pk__in=ingredient_ids)
    }
    for ingredient_id, data in required.items():
        ingredient = locked.get(ingredient_id)
        if ingredient is None:
            raise ValidationError(f"Không tìm thấy nguyên liệu: {data['ingredient'].name}")

        pack_size = ingredient.pack_size if ingredient.pack_size and ingredient.pack_size > 0 else Decimal('1')
        prep_in_stock_units = (ingredient.prep_stock or Decimal('0')) / pack_size
        total_available = (ingredient.current_stock or Decimal('0')) + prep_in_stock_units

        if total_available < data['quantity']:
            name = data['ingredient'].name
            curr = ingredient.current_stock or Decimal('0')
            prep = ingredient.prep_stock or Decimal('0')
            unit = ingredient.unit or ''
            sub_u = ingredient.unpacked_unit or unit
            req = data['quantity']
            raise ValidationError(
                f'Không đủ tồn kho nguyên liệu: {name} '
                f'(Kho tổng: {curr:.2f} {unit}, Chờ bán: {prep:.2f} {sub_u}, cần: {req:.2f} {unit}).'
            )

    bill_label = _resolve_bill_label(reference_id, invoice_code)
    transactions = []
    for ingredient_id, data in required.items():
        ingredient = locked[ingredient_id]
        pack_size = ingredient.pack_size if ingredient.pack_size and ingredient.pack_size > 0 else Decimal('1')
        req_stock = data['quantity']
        req_prep = data['prep_quantity']
        curr_prep = ingredient.prep_stock or Decimal('0')

        if pack_size > 1:
            if curr_prep < req_prep and (ingredient.current_stock or Decimal('0')) > 0:
                import math
                missing_prep = req_prep - curr_prep
                curr_main = ingredient.current_stock or Decimal('0')
                needed_units = Decimal(str(math.ceil(float(missing_prep / pack_size))))
                unpack_qty = min(curr_main, needed_units) if curr_main >= needed_units else curr_main
                added_prep = (unpack_qty * pack_size).quantize(Decimal('0.001'))
                ingredient.current_stock = (curr_main - unpack_qty).quantize(Decimal('0.001'))
                curr_prep = (curr_prep + added_prep).quantize(Decimal('0.001'))
                ingredient.prep_stock = curr_prep
                ingredient.save(update_fields=('current_stock', 'prep_stock', 'updated_at'))
                sub_u = ingredient.unpacked_unit or 'phần'
                StockTransaction.objects.create(
                    ingredient=ingredient,
                    transaction_type=StockTransaction.TransactionType.ISSUE,
                    quantity=-unpack_qty,
                    unit_cost=ingredient.average_cost,
                    balance_after=ingredient.current_stock,
                    prep_balance_after=ingredient.prep_stock,
                    reference_type='auto_unpack',
                    reference_id=reference_id,
                    note=f'Tự động tách {unpack_qty:g} {ingredient.unit} -> +{added_prep:g} {sub_u} chờ bán ({bill_label})',
                    created_by=user,
                )

            ingredient.prep_stock = max(Decimal('0'), (curr_prep - req_prep).quantize(Decimal('0.001')))
            ingredient.save(update_fields=('prep_stock', 'updated_at'))
            prep_fmt = f'{int(req_prep)}' if req_prep == int(req_prep) else f'{req_prep:.2f}'.rstrip('0').rstrip('.')
            transactions.append(StockTransaction.objects.create(
                ingredient=ingredient,
                transaction_type=StockTransaction.TransactionType.SALE,
                quantity=-req_stock,
                unit_cost=ingredient.average_cost,
                balance_after=ingredient.current_stock,
                prep_balance_after=ingredient.prep_stock,
                reference_type='order_prep',
                reference_id=reference_id,
                note=f'Tự động xuất bán {bill_label} (Trừ {prep_fmt} {ingredient.unpacked_unit} chờ bán)',
                created_by=user,
            ))
        elif curr_prep >= req_prep and curr_prep > 0:
            # Trừ hoàn toàn từ lượng đã xuất ra chờ bán (prep_stock)
            ingredient.prep_stock = (curr_prep - req_prep).quantize(Decimal('0.001'))
            ingredient.save(update_fields=('prep_stock', 'updated_at'))
            prep_fmt = f'{int(req_prep)}' if req_prep == int(req_prep) else f'{req_prep:.2f}'.rstrip('0').rstrip('.')
            transactions.append(StockTransaction.objects.create(
                ingredient=ingredient,
                transaction_type=StockTransaction.TransactionType.SALE,
                quantity=-req_stock,
                unit_cost=ingredient.average_cost,
                balance_after=ingredient.current_stock,
                prep_balance_after=ingredient.prep_stock,
                reference_type='order_prep',
                reference_id=reference_id,
                note=f'Tự động xuất bán {bill_label} (Trừ {prep_fmt} {ingredient.unpacked_unit} chờ bán)',
                created_by=user,
            ))
        elif curr_prep > 0:
            # Trừ hết phần chờ bán (prep_stock), phần còn thiếu trừ vào kho tổng (current_stock)
            used_prep = curr_prep
            used_stock_from_prep = used_prep / pack_size
            rem_stock = req_stock - used_stock_from_prep
            ingredient.prep_stock = Decimal('0')
            ingredient.current_stock -= rem_stock
            ingredient.save(update_fields=('current_stock', 'prep_stock', 'updated_at'))
            transactions.append(StockTransaction.objects.create(
                ingredient=ingredient,
                transaction_type=StockTransaction.TransactionType.SALE,
                quantity=-used_stock_from_prep,
                unit_cost=ingredient.average_cost,
                balance_after=ingredient.current_stock,
                prep_balance_after=Decimal('0'),
                reference_type='order_prep',
                reference_id=reference_id,
                note=f'Tự động xuất bán {bill_label} (Trừ {used_prep:.2f} {ingredient.unpacked_unit} chờ bán)',
                created_by=user,
            ))
            transactions.append(StockTransaction.objects.create(
                ingredient=ingredient,
                transaction_type=StockTransaction.TransactionType.SALE,
                quantity=-rem_stock,
                unit_cost=ingredient.average_cost,
                balance_after=ingredient.current_stock,
                prep_balance_after=Decimal('0'),
                reference_type='order',
                reference_id=reference_id,
                note=f'Tự động xuất kho bán hàng {bill_label}',
                created_by=user,
            ))
        else:
            # Nguyên liệu không có quy cách tách lẻ -> Trừ trực tiếp vào kho tổng (current_stock)
            ingredient.current_stock -= req_stock
            ingredient.save(update_fields=('current_stock', 'updated_at'))
            transactions.append(StockTransaction.objects.create(
                ingredient=ingredient,
                transaction_type=StockTransaction.TransactionType.SALE,
                quantity=-req_stock,
                unit_cost=ingredient.average_cost,
                balance_after=ingredient.current_stock,
                prep_balance_after=ingredient.prep_stock,
                reference_type='order',
                reference_id=reference_id,
                note=f'Tự động xuất kho bán hàng {bill_label}',
                created_by=user,
            ))
    return transactions


@transaction.atomic
def receive_stock(receipt, user):
    # Hàm này dùng để thực hiện xử lý nghiệp vụ hỗ trợ 'receive_stock' trong module services.py. Input: receipt, user. Output: trả về dữ liệu đã chuẩn hóa/tính toán theo logic nghiệp vụ.
    if receipt.status != StockReceipt.Status.DRAFT:
        raise ValidationError('Phiếu nhập không ở trạng thái nháp.')
    items = list(receipt.items.select_related('ingredient'))
    if not items:
        raise ValidationError('Phiếu nhập phải có ít nhất một nguyên liệu.')
    for item in items:
        ingredient = Ingredient.objects.select_for_update().get(pk=item.ingredient_id)
        old_stock = ingredient.current_stock
        new_stock = old_stock + item.quantity
        if new_stock:
            ingredient.average_cost = ((old_stock * ingredient.average_cost) + item.total_cost) / new_stock
        ingredient.current_stock = new_stock
        ingredient.save(update_fields=('current_stock', 'average_cost', 'updated_at'))
        StockTransaction.objects.create(
            ingredient=ingredient,
            transaction_type=StockTransaction.TransactionType.RECEIPT,
            quantity=item.quantity,
            unit_cost=item.unit_cost,
            balance_after=new_stock,
            prep_balance_after=ingredient.prep_stock,
            reference_type='stock_receipt',
            reference_id=receipt.pk,
            note=f'Nhập kho {receipt.receipt_code}',
            created_by=user,
        )
    receipt.status = StockReceipt.Status.CONFIRMED
    receipt.confirmed_at = timezone.now()
    receipt.save(update_fields=('status', 'confirmed_at'))


@transaction.atomic
def restore_stock_for_cancelled_sale(order_id, user=None, reason='', invoice_code=None):
    # Hàm này dùng để: Tự động hoàn trả lại đúng số NVL đã trừ vào Thẻ kho / Quầy chờ bán khi Hóa đơn bị Hủy hoặc Hoàn tác. (Input: order_id, user, reason; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if not order_id:
        return []

    already_restored = StockTransaction.objects.filter(
        reference_type__in=('order', 'order_prep'),
        reference_id=order_id,
        transaction_type=StockTransaction.TransactionType.RESTORE,
    ).exists()
    if already_restored:
        return []

    sale_txs = list(
        StockTransaction.objects.filter(
            reference_type__in=('order', 'order_prep'),
            reference_id=order_id,
            transaction_type=StockTransaction.TransactionType.SALE,
        ).select_related('ingredient')
    )
    if not sale_txs:
        return []

    ingredient_ids = list({tx.ingredient_id for tx in sale_txs})
    locked = {
        ing.pk: ing
        for ing in Ingredient.objects.select_for_update().filter(pk__in=ingredient_ids)
    }

    restore_transactions = []
    for tx in sale_txs:
        ing = locked.get(tx.ingredient_id)
        if ing is not None:
            restore_qty = abs(tx.quantity)
            pack_size = ing.pack_size if ing.pack_size and ing.pack_size > 0 else Decimal('1')
            if tx.reference_type == 'order_prep':
                exact_prep = None
                if 'Trừ ' in (tx.note or ''):
                    try:
                        part = tx.note.split('Trừ ')[1].split(' ')[0]
                        exact_prep = Decimal(part)
                    except Exception:
                        pass
                if exact_prep is None:
                    exact_prep = restore_qty * pack_size

                ing.prep_stock = ((ing.prep_stock or Decimal('0')) + exact_prep).quantize(Decimal('0.001'))
                ing.save(update_fields=('prep_stock', 'updated_at'))
            else:
                ing.current_stock += restore_qty
                ing.save(update_fields=('current_stock', 'updated_at'))

            bill_label = _resolve_bill_label(order_id, invoice_code=invoice_code)
            restore_note = f'Tự động hoàn kho do hủy/hoàn tác {bill_label}'
            if reason:
                restore_note += f': {reason}'
            restore_transactions.append(
                StockTransaction.objects.create(
                    ingredient=ing,
                    transaction_type=StockTransaction.TransactionType.RESTORE,
                    quantity=restore_qty,
                    unit_cost=tx.unit_cost or ing.average_cost,
                    balance_after=ing.current_stock,
                    prep_balance_after=ing.prep_stock,
                    reference_type=tx.reference_type,
                    reference_id=order_id,
                    note=restore_note[:255],
                    created_by=user or tx.created_by,
                )
            )
    return restore_transactions


def restore_stock_for_undone_sale(order_id, user=None, reason='', invoice_code=None):
    # Hàm này dùng để: Tương thích ngược: gọi restore_stock_for_cancelled_sale. (Input: order_id, user, reason; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    return restore_stock_for_cancelled_sale(order_id, user=user, reason=reason, invoice_code=invoice_code)


@transaction.atomic
def adjust_stock_for_invoice_edit(order, user=None, reason=''):
    # Hàm này dùng để: Tự động hoàn trả và trừ lại kho hàng khi sửa hóa đơn (thêm/bớt món, đổi số lượng món hoặc đồ uống).
    if not order or not order.pk:
        return []

    # 1. Tìm toàn bộ giao dịch SALE đã xuất trước đó của đơn hàng này và hoàn trả lại kho
    old_sale_txs = list(
        StockTransaction.objects.filter(
            reference_type__in=('order', 'order_prep'),
            reference_id=order.pk,
            transaction_type=StockTransaction.TransactionType.SALE,
        ).select_related('ingredient')
    )

    if old_sale_txs:
        ingredient_ids = list({tx.ingredient_id for tx in old_sale_txs})
        locked = {
            ing.pk: ing
            for ing in Ingredient.objects.select_for_update().filter(pk__in=ingredient_ids)
        }

        for tx in old_sale_txs:
            ing = locked.get(tx.ingredient_id)
            if ing is not None:
                restore_qty = abs(tx.quantity)
                pack_size = ing.pack_size if ing.pack_size and ing.pack_size > 0 else Decimal('1')
                if tx.reference_type == 'order_prep':
                    exact_prep = None
                    if 'Trừ ' in (tx.note or ''):
                        try:
                            part = tx.note.split('Trừ ')[1].split(' ')[0]
                            exact_prep = Decimal(part)
                        except Exception:
                            pass
                    if exact_prep is None:
                        exact_prep = restore_qty * pack_size

                    ing.prep_stock = ((ing.prep_stock or Decimal('0')) + exact_prep).quantize(Decimal('0.001'))
                    ing.save(update_fields=('prep_stock', 'updated_at'))
                else:
                    ing.current_stock += restore_qty
                    ing.save(update_fields=('current_stock', 'updated_at'))

        # Xóa các giao dịch SALE cũ của đơn này để xuất lại chính xác theo đơn mới
        StockTransaction.objects.filter(
            reference_type__in=('order', 'order_prep'),
            reference_id=order.pk,
            transaction_type=StockTransaction.TransactionType.SALE,
        ).delete()

    # 2. Xuất kho lại cho các món mới của đơn hàng sau khi sửa
    from sales.models import OrderItem
    active_items = list(order.items.filter(status=OrderItem.Status.ACTIVE))
    if active_items:
        inv_obj = getattr(order, 'invoice', None)
        inv_code = getattr(inv_obj, 'invoice_code', None) if inv_obj else None
        return deduct_for_sale(active_items, user, order.pk, invoice_code=inv_code)
    return []


def generate_receipt_code():
    # Hàm này dùng để thực hiện xử lý nghiệp vụ hỗ trợ 'generate_receipt_code' trong module services.py. Input: không có tham số đầu vào trực tiếp. Output: trả về dữ liệu đã chuẩn hóa/tính toán theo logic nghiệp vụ.
    today_str = timezone.localtime().strftime('%y%m%d')
    prefix = f'NK{today_str}-'
    latest = StockReceipt.objects.filter(receipt_code__startswith=prefix).order_by('-receipt_code').first()
    if latest:
        try:
            seq = int(latest.receipt_code.split('-')[-1]) + 1
        except Exception:
            seq = StockReceipt.objects.filter(receipt_code__startswith=prefix).count() + 1
    else:
        seq = 1
    return f'{prefix}{seq:03d}'


def generate_issue_code():
    # Hàm này dùng để thực hiện xử lý nghiệp vụ hỗ trợ 'generate_issue_code' trong module services.py. Input: không có tham số đầu vào trực tiếp. Output: trả về dữ liệu đã chuẩn hóa/tính toán theo logic nghiệp vụ.
    today_str = timezone.localtime().strftime('%y%m%d')
    prefix = f'XK{today_str}-'
    latest = StockIssue.objects.filter(issue_code__startswith=prefix).order_by('-issue_code').first()
    if latest:
        try:
            seq = int(latest.issue_code.split('-')[-1]) + 1
        except Exception:
            seq = StockIssue.objects.filter(issue_code__startswith=prefix).count() + 1
    else:
        seq = 1
    return f'{prefix}{seq:03d}'


def generate_adjustment_code():
    # Hàm này dùng để thực hiện xử lý nghiệp vụ hỗ trợ 'generate_adjustment_code' trong module services.py. Input: không có tham số đầu vào trực tiếp. Output: trả về dữ liệu đã chuẩn hóa/tính toán theo logic nghiệp vụ.
    today_str = timezone.localtime().strftime('%y%m%d')
    prefix = f'KK{today_str}-'
    latest = StockAdjustment.objects.filter(adjustment_code__startswith=prefix).order_by('-adjustment_code').first()
    if latest:
        try:
            seq = int(latest.adjustment_code.split('-')[-1]) + 1
        except Exception:
            seq = StockAdjustment.objects.filter(adjustment_code__startswith=prefix).count() + 1
    else:
        seq = 1
    return f'{prefix}{seq:03d}'


@transaction.atomic
def create_and_confirm_receipt(user, supplier, note, items_data, request=None):
    # Hàm này dùng để xử lý yêu cầu HTTP cho chức năng 'create_and_confirm_receipt' trong phân hệ inventory/services.py. Input: đối tượng HttpRequest (user, supplier, note, items_data, request). Output: trả về HttpResponse render giao diện HTML hoặc JsonResponse dữ liệu API.
    if not items_data:
        raise ValidationError('Phiếu nhập phải có ít nhất một nguyên liệu.')

    receipt_code = generate_receipt_code()
    receipt = StockReceipt.objects.create(
        receipt_code=receipt_code,
        supplier=supplier.strip() if supplier else '',
        note=note.strip() if note else '',
        status=StockReceipt.Status.CONFIRMED,
        confirmed_at=timezone.now(),
        created_by=user,
    )

    total_amount = Decimal(0)
    affected_ingredients = []

    for item in items_data:
        ing_id = item.get('ingredient_id')
        qty = Decimal(str(item.get('quantity', 0)).replace(',', '.'))
        cost = Decimal(str(item.get('unit_cost', 0)).replace(',', '.'))
        if qty <= 0:
            continue
        if cost < 0:
            cost = Decimal(0)

        ingredient = Ingredient.objects.select_for_update().get(pk=ing_id)
        if cost == 0 and ingredient.average_cost > 0:
            cost = ingredient.average_cost
        line_cost = qty * cost
        total_amount += line_cost

        StockReceiptItem.objects.create(
            receipt=receipt,
            ingredient=ingredient,
            quantity=qty,
            unit_cost=cost,
            total_cost=line_cost,
        )

        old_stock = ingredient.current_stock
        new_stock = old_stock + qty
        if new_stock > 0 and cost > 0:
            ingredient.average_cost = ((old_stock * ingredient.average_cost) + line_cost) / new_stock
        ingredient.current_stock = new_stock
        ingredient.save(update_fields=('current_stock', 'average_cost', 'updated_at'))

        StockTransaction.objects.create(
            ingredient=ingredient,
            transaction_type=StockTransaction.TransactionType.RECEIPT,
            quantity=qty,
            unit_cost=cost,
            balance_after=new_stock,
            prep_balance_after=ingredient.prep_stock,
            reference_type='stock_receipt',
            reference_id=receipt.pk,
            note=f'Nhập kho {receipt.receipt_code}' + (f' ({supplier})' if supplier else ''),
            created_by=user,
        )
        affected_ingredients.append(ingredient)

    receipt.total_amount = total_amount
    receipt.save(update_fields=('total_amount',))

    from .views import update_product_cost_from_recipe
    for ing in affected_ingredients:
        recipe_ids = RecipeItem.objects.filter(ingredient=ing).values_list('recipe_id', flat=True).distinct()
        for r in Recipe.objects.filter(id__in=recipe_ids, is_active=True).select_related('product'):
            if r.product:
                update_product_cost_from_recipe(r.product)

    log_desc = f'Nhập kho số {receipt.receipt_code} từ {supplier or "nhà cung cấp lẻ"}: {len(items_data)} mặt hàng, tổng tiền {total_amount:,.0f} đ'
    log_activity(
        actor=user,
        action=ActivityLog.Action.STOCK_RECEIPT,
        description=log_desc,
        reason=note or 'Nhập nguyên vật liệu vào kho',
        request=request,
        object_type='StockReceipt',
        object_id=receipt.pk,
    )

    return receipt


@transaction.atomic
def create_and_confirm_issue(user, issue_type, receiver, note, items_data, request=None):
    # Hàm này dùng để xử lý yêu cầu HTTP cho chức năng 'create_and_confirm_issue' trong phân hệ inventory/services.py. Input: đối tượng HttpRequest (user, issue_type, receiver, note, items_data, request). Output: trả về HttpResponse render giao diện HTML hoặc JsonResponse dữ liệu API.
    if not items_data:
        raise ValidationError('Phiếu xuất phải có ít nhất một nguyên liệu.')

    issue_code = generate_issue_code()
    effective_type = issue_type or StockIssue.IssueType.MANUAL
    issue = StockIssue.objects.create(
        issue_code=issue_code,
        issue_type=effective_type,
        receiver=receiver.strip() if receiver else '',
        note=note.strip() if note else '',
        status=StockIssue.Status.CONFIRMED,
        created_by=user,
    )

    total_amount = Decimal(0)
    is_unpack_to_prep = effective_type in (StockIssue.IssueType.MANUAL, StockIssue.IssueType.INTERNAL)

    for item in items_data:
        ing_id = item.get('ingredient_id')
        qty = Decimal(str(item.get('quantity', 0)).replace(',', '.'))
        if qty <= 0:
            continue

        ingredient = Ingredient.objects.select_for_update().get(pk=ing_id)
        if ingredient.current_stock < qty:
            raise ValidationError(
                f'Nguyên liệu "{ingredient.name}" trong kho tổng chỉ còn {ingredient.current_stock:.2f} {ingredient.unit}, '
                f'không đủ để xuất {qty:.2f} {ingredient.unit}!'
            )

        unit_cost = ingredient.average_cost
        line_cost = qty * unit_cost
        total_amount += line_cost

        StockIssueItem.objects.create(
            issue=issue,
            ingredient=ingredient,
            quantity=qty,
            unit_cost=unit_cost,
            total_cost=line_cost,
        )

        new_stock = ingredient.current_stock - qty
        ingredient.current_stock = new_stock

        pack_size = ingredient.pack_size if ingredient.pack_size and ingredient.pack_size > 0 else Decimal('1')
        added_prep = qty * pack_size
        if is_unpack_to_prep:
            ingredient.prep_stock = (ingredient.prep_stock or Decimal('0')) + added_prep
            ingredient.save(update_fields=('current_stock', 'prep_stock', 'updated_at'))
            tx_note = (
                f'Xuất tách kho {issue.issue_code}: {qty:g} {ingredient.unit} -> '
                f'+{added_prep:g} {ingredient.unpacked_unit or "hộp"} đang chờ bán'
            )
            if note:
                tx_note += f' ({note})'
        else:
            ingredient.save(update_fields=('current_stock', 'updated_at'))
            tx_note = f'Xuất kho {issue.issue_code} ({issue.get_issue_type_display()})' + (f' - {note}' if note else '')

        StockTransaction.objects.create(
            ingredient=ingredient,
            transaction_type=StockTransaction.TransactionType.ISSUE,
            quantity=-qty,
            unit_cost=unit_cost,
            balance_after=new_stock,
            prep_balance_after=ingredient.prep_stock,
            reference_type='stock_issue',
            reference_id=issue.pk,
            note=tx_note[:255],
            created_by=user,
        )

    issue.total_amount = total_amount
    issue.save(update_fields=('total_amount',))

    log_desc = f'Xuất kho số {issue.issue_code} ({issue.get_issue_type_display()}): {len(items_data)} mặt hàng, tổng giá trị {total_amount:,.0f} đ'
    log_activity(
        actor=user,
        action=ActivityLog.Action.WAREHOUSE,
        description=log_desc,
        reason=note or issue.get_issue_type_display(),
        request=request,
        object_type='StockIssue',
        object_id=issue.pk,
    )

    return issue


@transaction.atomic
def create_and_confirm_adjustment(user, note, items_data, request=None):
    # Hàm này dùng để xử lý yêu cầu HTTP cho chức năng 'create_and_confirm_adjustment' trong phân hệ inventory/services.py. Input: đối tượng HttpRequest (user, note, items_data, request). Output: trả về HttpResponse render giao diện HTML hoặc JsonResponse dữ liệu API.
    if not items_data:
        raise ValidationError('Phiếu kiểm kê phải có ít nhất một nguyên liệu.')

    adjustment_code = generate_adjustment_code()
    adjustment = StockAdjustment.objects.create(
        adjustment_code=adjustment_code,
        note=note.strip() if note else '',
        created_by=user,
    )

    total_diff_amount = Decimal(0)
    adjusted_count = 0

    for item in items_data:
        ing_id = item.get('ingredient_id')
        actual_stock = Decimal(str(item.get('actual_stock', 0)).replace(',', '.'))
        if actual_stock < 0:
            actual_stock = Decimal(0)

        ingredient = Ingredient.objects.select_for_update().get(pk=ing_id)
        system_stock = ingredient.current_stock
        diff_qty = actual_stock - system_stock
        unit_cost = ingredient.average_cost
        diff_amt = diff_qty * unit_cost
        total_diff_amount += diff_amt

        StockAdjustmentItem.objects.create(
            adjustment=adjustment,
            ingredient=ingredient,
            system_stock=system_stock,
            actual_stock=actual_stock,
            diff_quantity=diff_qty,
            unit_cost=unit_cost,
            diff_amount=diff_amt,
        )

        if diff_qty != 0:
            adjusted_count += 1
            ingredient.current_stock = actual_stock
            ingredient.save(update_fields=('current_stock', 'updated_at'))

            tx_type = StockTransaction.TransactionType.INCREASE if diff_qty > 0 else StockTransaction.TransactionType.DECREASE
            StockTransaction.objects.create(
                ingredient=ingredient,
                transaction_type=tx_type,
                quantity=diff_qty,
                unit_cost=unit_cost,
                balance_after=actual_stock,
                prep_balance_after=ingredient.prep_stock,
                reference_type='stock_adjustment',
                reference_id=adjustment.pk,
                note=f'Kiểm kê cân đối kho {adjustment.adjustment_code}' + (f': {note}' if note else ''),
                created_by=user,
            )

    adjustment.total_diff_amount = total_diff_amount
    adjustment.save(update_fields=('total_diff_amount',))

    log_desc = f'Kiểm kê cân đối kho số {adjustment.adjustment_code}: điều chỉnh {adjusted_count} mặt hàng, tổng chênh lệch {total_diff_amount:,.0f} đ'
    log_activity(
        actor=user,
        action=ActivityLog.Action.WAREHOUSE,
        description=log_desc,
        reason=note or 'Kiểm kê định kỳ cân đối sổ sách',
        request=request,
        object_type='StockAdjustment',
        object_id=adjustment.pk,
    )

    return adjustment


def get_products_availability(product_ids=None, deduct_open_orders=False):
    """Tính số phần còn lại có thể bán và trạng thái hết nguyên liệu cho từng món theo Định lượng (Recipe) & tồn kho hiện tại."""
    recipe_qs = RecipeItem.objects.filter(recipe__is_active=True).select_related('recipe', 'ingredient')
    if product_ids is not None:
        recipe_qs = recipe_qs.filter(recipe__product_id__in=product_ids)

    grouped = {}
    all_ing_map = {}
    for ri in recipe_qs:
        pid = ri.recipe.product_id
        grouped.setdefault(pid, []).append(ri)
        if ri.ingredient_id and ri.ingredient:
            all_ing_map[ri.ingredient_id] = ri.ingredient

    reserved_by_ing = {}
    if deduct_open_orders:
        from sales.models import Order, OrderItem
        open_items = list(
            OrderItem.objects.filter(
                order__status__in=[Order.Status.DRAFT, Order.Status.CONFIRMED],
                status=OrderItem.Status.ACTIVE,
            ).values('product_id', 'quantity')
        )
        if open_items:
            open_pids = {oi['product_id'] for oi in open_items if oi['product_id']}
            open_recipes = grouped if product_ids is None else {}
            if product_ids is not None and open_pids:
                for ri in RecipeItem.objects.filter(recipe__is_active=True, recipe__product_id__in=open_pids).select_related('recipe', 'ingredient'):
                    open_recipes.setdefault(ri.recipe.product_id, []).append(ri)
            for oi in open_items:
                qty = Decimal(str(oi['quantity'] or 0))
                if qty <= 0:
                    continue
                for ri in open_recipes.get(oi['product_id'], []):
                    if ri.ingredient is None:
                        continue
                    req_s = convert_recipe_to_stock_qty(ri.ingredient, ri.quantity, ri.unit)
                    reserved_by_ing[ri.ingredient_id] = reserved_by_ing.get(ri.ingredient_id, Decimal('0')) + (req_s * qty)

    eps = Decimal('0.000000001')
    availability = {}
    for pid, items in grouped.items():
        min_servings = None
        missing = []
        for ri in items:
            ing = ri.ingredient
            if ing is None:
                continue
            pack_size = ing.pack_size if ing.pack_size and ing.pack_size > 0 else Decimal('1')
            prep_in_stock = (ing.prep_stock or Decimal('0')) / pack_size
            raw_avail = (ing.current_stock or Decimal('0')) + prep_in_stock
            total_avail = max(Decimal('0'), raw_avail - reserved_by_ing.get(ing.id, Decimal('0')))
            req_per_serving = convert_recipe_to_stock_qty(ing, ri.quantity, ri.unit)
            if req_per_serving <= 0:
                continue
            possible = int((total_avail + eps) // req_per_serving) if total_avail > 0 else 0
            if min_servings is None or possible < min_servings:
                min_servings = possible
            if (total_avail + eps) < req_per_serving:
                missing.append(ing.name)

        if min_servings is None:
            availability[pid] = {
                'has_recipe': False,
                'available_servings': None,
                'is_out_of_stock': False,
                'missing_ingredients': [],
            }
        else:
            availability[pid] = {
                'has_recipe': True,
                'available_servings': max(0, min_servings),
                'is_out_of_stock': min_servings <= 0,
                'missing_ingredients': missing,
            }
    return availability


def get_pos_stock_sync_payload(product_ids=None):
    """Trả về payload đầy đủ để POS đồng bộ tức thì số lượng gợi ý theo Kho tổng + Suất chờ bán + các bàn đang gọi món."""
    recipe_qs = RecipeItem.objects.filter(recipe__is_active=True).select_related('recipe', 'ingredient')
    if product_ids is not None:
        recipe_qs = recipe_qs.filter(recipe__product_id__in=product_ids)

    raw_ingredients = {}
    product_recipes = {}
    for ri in recipe_qs:
        ing = ri.ingredient
        if ing is None:
            continue
        pack_size = ing.pack_size if ing.pack_size and ing.pack_size > 0 else Decimal('1')
        if str(ing.id) not in raw_ingredients:
            raw_avail = (ing.current_stock or Decimal('0')) + ((ing.prep_stock or Decimal('0')) / pack_size)
            raw_ingredients[str(ing.id)] = {
                'avail_stock': float(raw_avail),
                'name': ing.name,
            }
        req_s = convert_recipe_to_stock_qty(ing, ri.quantity, ri.unit)
        if req_s > 0:
            product_recipes.setdefault(str(ri.recipe.product_id), []).append({
                'ing_id': str(ing.id),
                'req_stock': float(req_s),
            })

    avail = get_products_availability(product_ids=product_ids, deduct_open_orders=True)
    return {
        'availability': {str(k): v for k, v in avail.items()},
        'raw_ingredients': raw_ingredients,
        'product_recipes': product_recipes,
    }
