# Xử lý toàn bộ view và API của phân hệ Kho hàng: Quản lý tách Thùng -> Hộp, Báo cáo Xuất - Nhập - Tồn, Kiểm kê kho và Định lượng nguyên liệu (BOM).
import csv
import datetime
import json
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from accounts.decorators import inventory_permission_required, role_required
from catalog.models import Category, Ingredient, Product

from .conversions import calculate_recipe_item_cost, convert_recipe_to_stock_qty
from .models import (
    Recipe, RecipeItem, StockReceipt, StockReceiptItem,
    StockTransaction, StockIssue, StockIssueItem, StockAdjustment, StockAdjustmentItem
)
from .services import (
    create_and_confirm_receipt,
    create_and_confirm_issue,
    create_and_confirm_adjustment,
)


def update_product_cost_from_recipe(product):
    # Hàm này dùng để: Tự động tính lại giá vốn món ăn từ tổng định lượng nguyên liệu (có quy đổi đơn vị). (Input: product; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    recipe = getattr(product, 'recipe', None)
    if not recipe or not recipe.is_active:
        return Decimal(0)

    total_cost = Decimal(0)
    for item in recipe.items.select_related('ingredient'):
        if item.ingredient and item.ingredient.is_active:
            total_cost += calculate_recipe_item_cost(item.ingredient, item.quantity, item.unit)

    product.cost_price = total_cost
    product.save(update_fields=('cost_price', 'updated_at'))
    return total_cost


def _parse_filter_date_range(range_type='this_month', start_str=None, end_str=None):
    # Hàm này dùng để thực hiện xử lý nghiệp vụ hỗ trợ '_parse_filter_date_range' trong module views.py. Input: range_type, start_str, end_str. Output: trả về dữ liệu đã chuẩn hóa/tính toán theo logic nghiệp vụ.
    now = timezone.localtime()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = now.replace(hour=23, minute=59, second=59, microsecond=999999)

    if range_type == 'today':
        return today_start, today_end, f"Hôm nay ({now.strftime('%d/%m/%Y')})"
    elif range_type == 'yesterday':
        y_start = today_start - datetime.timedelta(days=1)
        y_end = y_start.replace(hour=23, minute=59, second=59, microsecond=999999)
        return y_start, y_end, f"Hôm qua ({y_start.strftime('%d/%m/%Y')})"
    elif range_type == '7days':
        start = today_start - datetime.timedelta(days=6)
        return start, today_end, f"7 ngày qua ({start.strftime('%d/%m')} - {today_end.strftime('%d/%m/%Y')})"
    elif range_type == 'this_month':
        start = today_start.replace(day=1)
        return start, today_end, f"Tháng này ({start.strftime('%d/%m')} - {today_end.strftime('%d/%m/%Y')})"
    elif range_type == 'last_month':
        first_this_month = today_start.replace(day=1)
        last_month_end = first_this_month - datetime.timedelta(seconds=1)
        last_month_start = last_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return last_month_start, last_month_end, f"Tháng trước ({last_month_start.strftime('%d/%m')} - {last_month_end.strftime('%d/%m/%Y')})"
    elif range_type == 'custom' and start_str and end_str:
        try:
            s_date = datetime.datetime.strptime(start_str, '%Y-%m-%d').date()
            e_date = datetime.datetime.strptime(end_str, '%Y-%m-%d').date()
            start = timezone.make_aware(datetime.datetime.combine(s_date, datetime.time.min))
            end = timezone.make_aware(datetime.datetime.combine(e_date, datetime.time.max))
            return start, end, f"Từ {start.strftime('%d/%m/%Y')} đến {end.strftime('%d/%m/%Y')}"
        except Exception:
            pass
    # Mặc định tháng này
    start = today_start.replace(day=1)
    return start, today_end, f"Tháng này ({start.strftime('%d/%m')} - {today_end.strftime('%d/%m/%Y')})"


def _ensure_sample_ingredients_exist():
    # Hàm này dùng để: Tự động thêm một số nguyên liệu mẫu nếu chưa có nhiều nguyên liệu (Tồn kho mặc định = 0). (Input: không có tham số đầu vào trực tiếp; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if Ingredient.objects.filter(is_active=True).count() >= 8:
        return
    sample_data = [
        {'code': 'NL-THITBO', 'name': 'Thịt bò phi lê', 'group': 'Thịt & Hải sản', 'unit': 'Kg', 'pack_size': Decimal('10'), 'unpacked_unit': 'phần', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('5.0'), 'average_cost': Decimal('240000'), 'supplier': 'Cty TNHH Thực phẩm Sạch'},
        {'code': 'NL-THITHEO', 'name': 'Thịt heo ba chỉ', 'group': 'Thịt & Hải sản', 'unit': 'Kg', 'pack_size': Decimal('10'), 'unpacked_unit': 'phần', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('6.0'), 'average_cost': Decimal('125000'), 'supplier': 'Cty TNHH Thực phẩm Sạch'},
        {'code': 'NL-XUCSICH', 'name': 'Xúc xích Đức xông khói', 'group': 'Thịt & Hải sản', 'unit': 'Gói', 'pack_size': Decimal('10'), 'unpacked_unit': 'phần', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('10.0'), 'average_cost': Decimal('48000'), 'supplier': 'Nhà phân phối CP'},
        {'code': 'NL-PHOMAI', 'name': 'Phô mai Mozzarella sợi', 'group': 'Bơ sữa & Phô mai', 'unit': 'Thùng', 'pack_size': Decimal('10'), 'unpacked_unit': 'hộp', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('2.0'), 'average_cost': Decimal('1800000'), 'supplier': 'Anchor Food', 'storage_area': 'dry'},
        {'code': 'NL-BOSUA', 'name': 'Bơ lạt thơm béo', 'group': 'Bơ sữa & Phô mai', 'unit': 'Thùng', 'pack_size': Decimal('24'), 'unpacked_unit': 'hộp', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('2.0'), 'average_cost': Decimal('1560000'), 'supplier': 'Anchor Food', 'storage_area': 'dry'},
        {'code': 'NL-TRUNGGA', 'name': 'Trứng gà tươi', 'group': 'Trứng sữa', 'unit': 'Vỉ', 'pack_size': Decimal('30'), 'unpacked_unit': 'quả', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('3.0'), 'average_cost': Decimal('96000'), 'supplier': 'Trang trại Ba Huân', 'storage_area': 'dry'},
        {'code': 'NL-BANHTRANG', 'name': 'Bánh tráng phơi sương', 'group': 'Trứng & Đồ khô', 'unit': 'Thùng', 'pack_size': Decimal('20'), 'unpacked_unit': 'hộp (xấp)', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('2.0'), 'average_cost': Decimal('360000'), 'supplier': 'Cơ sở bánh tráng Tây Ninh', 'storage_area': 'dry'},
        {'code': 'NL-BAPCAI', 'name': 'Bắp cải tím Đà Lạt', 'group': 'Rau củ quả', 'unit': 'Kg', 'pack_size': Decimal('10'), 'unpacked_unit': 'phần', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('3.0'), 'average_cost': Decimal('22000'), 'supplier': 'Vườn rau Đà Lạt'},
        {'code': 'NL-XALACH', 'name': 'Xà lách mỡ xoăn', 'group': 'Rau củ quả', 'unit': 'Kg', 'pack_size': Decimal('10'), 'unpacked_unit': 'phần', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('4.0'), 'average_cost': Decimal('35000'), 'supplier': 'Vườn rau Đà Lạt'},
        {'code': 'NL-SOTMAYO', 'name': 'Sốt Mayonnaise Kewpie', 'group': 'Gia vị & Sốt', 'unit': 'Thùng', 'pack_size': Decimal('12'), 'unpacked_unit': 'hộp', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('2.0'), 'average_cost': Decimal('660000'), 'supplier': 'Kewpie VN', 'storage_area': 'dry'},
        {'code': 'NL-TUONGOT', 'name': 'Tương ớt cay nồng Cholimex', 'group': 'Gia vị & Sốt', 'unit': 'Thùng', 'pack_size': Decimal('24'), 'unpacked_unit': 'hộp', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('2.0'), 'average_cost': Decimal('384000'), 'supplier': 'Cholimex Food', 'storage_area': 'dry'},
        {'code': 'NL-DAUAN', 'name': 'Dầu ăn Neptune Gold (5L)', 'group': 'Gia vị & Sốt', 'unit': 'Thùng', 'pack_size': Decimal('4'), 'unpacked_unit': 'hộp (can 5L)', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('2.0'), 'average_cost': Decimal('980000'), 'supplier': 'Calofic VN', 'storage_area': 'dry'},
        {'code': 'NL-TRADAO', 'name': 'Cốt trà đào Cozy túi lọc', 'group': 'Đồ uống & Pha chế', 'unit': 'Thùng', 'pack_size': Decimal('12'), 'unpacked_unit': 'hộp', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('2.0'), 'average_cost': Decimal('384000'), 'supplier': 'Cozy Tea', 'storage_area': 'beverage'},
        {'code': 'NL-COCA', 'name': 'Nước ngọt Coca-Cola lon 320ml', 'group': 'Đồ uống & Pha chế', 'unit': 'Thùng', 'pack_size': Decimal('24'), 'unpacked_unit': 'lon', 'current_stock': Decimal('0'), 'minimum_stock': Decimal('5.0'), 'average_cost': Decimal('198000'), 'supplier': 'Đại lý nước ngọt Kim Phát', 'storage_area': 'beverage'},
    ]
    for d in sample_data:
        Ingredient.objects.get_or_create(code=d['code'], defaults=d)


def _format_xnt_qty(val, unit, pack_size, unpacked_unit, mode='base', ing_code='', ing_name=''):
    # Định dạng số lượng Xuất - Nhập - Tồn trực quan kèm đơn vị (Thùng/Kg/Lít và quy đổi lon/hộp/g/ml).
    v = float(val or 0)
    if abs(v) < 1e-6:
        return '0'

    sign = '-' if v < 0 else ''
    abs_v = abs(v)
    u = (unit or '').strip()
    u_lower = u.lower()
    sub = (unpacked_unit or '').strip()
    sub_lower = sub.lower()
    psz = float(pack_size or 1)
    is_weight_vol = u_lower in ('kg', 'lít', 'lit', 'l')
    code_up = (ing_code or '').strip().upper()
    name_low = (ing_name or '').strip().lower()

    def _fmt_num(num):
        if abs(num - round(num)) <= 0.05 and num >= 0.95:
            return str(int(round(num)))
        for dec in (2, 3, 4):
            s = f'{num:.{dec}f}'.rstrip('0').rstrip('.')
            if s and s != '0':
                return s
        return f'{num:g}'

    def _infer_container_measure(qty_val):
        container_words = ('hộp', 'chai', 'hũ', 'lọ', 'bịch', 'túi', 'gói', 'can')
        if not any(w == sub_lower or sub_lower.startswith(w) for w in container_words):
            return None
        if code_up == 'NL-SUA' or 'sữa đặc' in name_low:
            factor, u_out = 380.0, 'g'
        elif code_up == 'NL-TUONGOT' or 'tương ớt' in name_low:
            factor, u_out = 270.0, 'g'
        elif code_up == 'NL-SOTMAYO' or 'mayonnaise' in name_low:
            factor, u_out = 300.0, 'g'
        elif code_up == 'NL-BOSUA' or 'bơ lạt' in name_low:
            factor, u_out = 200.0, 'g'
        elif code_up in ('NL-TRATHAID', 'NL-TRATHAIX', 'NL-TRADAO') or 'trà thái' in name_low or 'trà đào' in name_low:
            factor, u_out = 400.0, 'g'
        elif code_up == 'NL-DAUAN' or 'dầu ăn' in name_low:
            factor, u_out = 5000.0, 'ml'
        elif any(k in name_low for k in ('nước', 'mắm', 'sữa tươi', 'dầu', 'cốt', 'giấm', 'gia vị gỏi', 'sốt gỏi')):
            factor, u_out = 1000.0, 'ml'
        else:
            factor, u_out = 1000.0, 'g'
        total = int(round(qty_val * factor))
        if total < 1:
            total = 1
        return f'{total} {u_out}'

    def _try_extract_sub_measure(sub_label, qty_val):
        import re
        m = re.search(r'\((\d+(?:\.\d+)?)\s*(kg|g|gr|l|lít|lit|ml)\)', sub_label, re.IGNORECASE)
        if not m:
            return None
        factor = float(m.group(1))
        unit_m = m.group(2).lower()
        total = qty_val * factor
        if unit_m == 'kg':
            if total < 1:
                return f'{_fmt_num(total * 1000)} g'
            return f'{_fmt_num(total)} Kg'
        if unit_m in ('g', 'gr'):
            return f'{_fmt_num(total)} g'
        if unit_m in ('l', 'lít', 'lit'):
            if total < 1:
                return f'{_fmt_num(total * 1000)} ml'
            return f'{_fmt_num(total)} Lít'
        if unit_m == 'ml':
            return f'{_fmt_num(total)} ml'
        return None

    # 1. Đơn vị Kg / Lít: dưới 1 đổi sang g / ml; từ 1 trở lên giữ Kg / Lít
    if is_weight_vol:
        if abs_v < 1:
            if u_lower == 'kg':
                g_val = max(1, int(round(abs_v * 1000)))
                return f'{sign}{g_val} g'
            ml_val = max(1, int(round(abs_v * 1000)))
            return f'{sign}{ml_val} ml'

        base_s = f'{abs_v:.3f}'.rstrip('0').rstrip('.')
        base_str = f'{sign}{base_s} {u}'.strip()
        if mode == 'issue' and psz > 1 and sub and sub_lower != u_lower:
            sub_fmt = _fmt_num(abs_v * psz)
            return f'{base_str} ({sub_fmt} {sub})'
        return base_str

    # 2. Hàng đóng gói có quy cách (Thùng -> lon/hộp/gói, Hộp -> phần, Vỉ -> quả...)
    if psz > 1 and sub and sub_lower != u_lower:
        if abs_v < 1:
            sub_qty = abs_v * psz
            if sub_qty < 1:
                extracted = _try_extract_sub_measure(sub, sub_qty)
                if extracted:
                    return f'{sign}{extracted}'
                inferred = _infer_container_measure(sub_qty)
                if inferred:
                    return f'{sign}{inferred}'
            whole_sub = int(sub_qty)
            frac_sub = sub_qty - whole_sub
            if whole_sub >= 1 and frac_sub > 0.05:
                rem_measure = _try_extract_sub_measure(sub, frac_sub) or _infer_container_measure(frac_sub)
                if rem_measure:
                    return f'{sign}{whole_sub} {sub} {rem_measure}'
            sub_fmt = str(max(1, int(round(sub_qty)))) if sub_qty >= 0.95 else _fmt_num(sub_qty)
            return f'{sign}{sub_fmt} {sub}'

        whole = int(abs_v)
        frac = abs_v - whole
        rem_sub = round(frac * psz)
        if rem_sub >= int(round(psz)):
            whole += 1
            rem_sub = 0

        if rem_sub > 0:
            base_str = f'{sign}{whole} {u} {rem_sub} {sub}'.strip()
        else:
            base_str = f'{sign}{whole} {u}'.strip()

        if mode == 'issue':
            sub_fmt = _fmt_num(abs_v * psz)
            return f'{base_str} ({sub_fmt} {sub})'
        return base_str

    # 3. Đơn vị thông thường không có quy cách phụ
    s = f'{abs_v:.3f}'.rstrip('0').rstrip('.')
    return f'{sign}{s} {u}'.strip()


def _compute_xnt_report(start_date, end_date, group=None, query=None, low_stock_only=False, warehouse=None):
    # Hàm này dùng để thực hiện xử lý nghiệp vụ hỗ trợ '_compute_xnt_report' trong module views.py. Input: start_date, end_date, group, query, low_stock_only, warehouse. Output: trả về dữ liệu đã chuẩn hóa/tính toán theo logic nghiệp vụ.
    _ensure_sample_ingredients_exist()
    now = timezone.localtime()

    qs = Ingredient.objects.filter(is_active=True)
    if warehouse and warehouse in ['fresh', 'dry', 'beverage']:
        qs = qs.filter(storage_area=warehouse)
    if group:
        qs = qs.filter(group=group)
    if query:
        qs = qs.filter(Q(code__icontains=query) | Q(name__icontains=query) | Q(group__icontains=query))

    ingredients = list(qs.order_by('storage_area', 'group', 'name'))
    if not ingredients:
        return [], {
            'total_inventory_value': 0,
            'total_inventory_value_formatted': '0 đ',
            'total_ingredients_count': 0,
            'low_stock_count': 0,
            'total_receipt_value': 0,
            'total_receipt_value_formatted': '0 đ',
            'total_sale_value': 0,
            'total_sale_value_formatted': '0 đ',
            'total_issue_value': 0,
            'total_issue_value_formatted': '0 đ',
        }

    ing_ids = [ing.id for ing in ingredients]
    all_txs = list(StockTransaction.objects.filter(ingredient_id__in=ing_ids).order_by('created_at'))

    # Phân loại giao dịch theo ingredient_id
    txs_in_period = {}
    txs_after_period = {}
    for tx in all_txs:
        i_id = tx.ingredient_id
        if start_date <= tx.created_at <= end_date:
            txs_in_period.setdefault(i_id, []).append(tx)
        elif tx.created_at > end_date:
            txs_after_period.setdefault(i_id, []).append(tx)

    report_rows = []
    total_inventory_val = Decimal(0)
    total_receipt_val = Decimal(0)
    total_sale_val = Decimal(0)
    total_issue_val = Decimal(0)
    low_stock_count = 0

    for ing in ingredients:
        i_id = ing.id
        cost = ing.average_cost

        # Tính closing_stock tại thời điểm end_date
        if end_date >= now:
            closing_stock = ing.current_stock
        else:
            # Trừ đi các biến động xảy ra sau end_date
            future_delta = Decimal(0)
            for ftx in txs_after_period.get(i_id, []):
                if ftx.reference_type == 'order_prep':
                    continue
                future_delta += ftx.quantity
            closing_stock = ing.current_stock - future_delta

        # Tính tổng biến động trong kỳ
        receipt_qty = Decimal(0)
        sale_qty = Decimal(0)
        direct_sale_qty = Decimal(0)
        issue_qty = Decimal(0)
        adjust_qty = Decimal(0)

        for tx in txs_in_period.get(i_id, []):
            ttype = tx.transaction_type
            qty = tx.quantity
            if ttype == StockTransaction.TransactionType.RECEIPT:
                receipt_qty += qty
            elif ttype == StockTransaction.TransactionType.SALE:
                sale_qty += abs(qty)
                if tx.reference_type != 'order_prep':
                    direct_sale_qty += abs(qty)
            elif ttype == StockTransaction.TransactionType.RESTORE:
                sale_qty = max(Decimal(0), sale_qty - abs(qty))
                if tx.reference_type != 'order_prep':
                    direct_sale_qty = max(Decimal(0), direct_sale_qty - abs(qty))
            elif ttype == StockTransaction.TransactionType.ISSUE:
                issue_qty += abs(qty)
            elif ttype in (StockTransaction.TransactionType.INCREASE, StockTransaction.TransactionType.DECREASE):
                adjust_qty += qty

        # opening_stock = closing_stock - (receipt_qty - direct_sale_qty - issue_qty + adjust_qty)
        net_in_period = receipt_qty - direct_sale_qty - issue_qty + adjust_qty
        opening_stock = closing_stock - net_in_period

        # Giá trị
        opening_val = opening_stock * cost
        receipt_val = receipt_qty * cost
        sale_val = sale_qty * cost
        issue_val = issue_qty * cost
        closing_val = closing_stock * cost

        is_low = closing_stock <= ing.minimum_stock
        if is_low:
            low_stock_count += 1

        if low_stock_only and not is_low:
            continue

        total_inventory_val += closing_val
        total_receipt_val += receipt_val
        total_sale_val += sale_val
        total_issue_val += issue_val

        prep_raw = ing.prep_stock or Decimal('0')
        pack_sz = ing.pack_size or Decimal('1')
        if abs(prep_raw - round(prep_raw)) < Decimal('0.001'):
            prep_clean = Decimal(str(int(round(float(prep_raw)))))
        else:
            prep_clean = prep_raw
        prep_fmt = f'{prep_clean:g}' if hasattr(prep_clean, '__format__') else str(prep_clean)
        if '.' in prep_fmt:
            prep_fmt = f'{prep_clean:.2f}'.rstrip('0').rstrip('.')

        report_rows.append({
            'id': ing.id,
            'storage_area': ing.storage_area,
            'storage_area_name': ing.storage_area_display,
            'storage_area_short': ing.storage_area_short,
            'portions_wait': ing.portions_wait_display,
            'pack_size': float(ing.pack_size or 1),
            'unpacked_unit': ing.unpacked_unit or 'hộp',
            'prep_stock': float(prep_clean),
            'prep_stock_formatted': prep_fmt,
            'pack_rule_display': ing.pack_rule_display,
            'code': ing.code,
            'name': ing.name,
            'group': ing.group or 'Khác',
            'unit': ing.unit,
            'average_cost': float(cost),
            'cost_formatted': f'{cost:,.0f}'.replace(',', '.'),
            'opening_stock': float(opening_stock),
            'opening_stock_formatted': _format_xnt_qty(opening_stock, ing.unit, pack_sz, ing.unpacked_unit, mode='base', ing_code=ing.code, ing_name=ing.name),
            'opening_val': float(opening_val),
            'opening_val_formatted': f'{opening_val:,.0f}'.replace(',', '.'),
            'receipt_qty': float(receipt_qty),
            'receipt_qty_formatted': _format_xnt_qty(receipt_qty, ing.unit, pack_sz, ing.unpacked_unit, mode='base', ing_code=ing.code, ing_name=ing.name),
            'receipt_val': float(receipt_val),
            'receipt_val_formatted': f'{receipt_val:,.0f}'.replace(',', '.'),
            'sale_qty': float(sale_qty),
            'sale_qty_formatted': _format_xnt_qty(sale_qty, ing.unit, pack_sz, ing.unpacked_unit, mode='sale', ing_code=ing.code, ing_name=ing.name),
            'sale_val': float(sale_val),
            'sale_val_formatted': f'{sale_val:,.0f}'.replace(',', '.'),
            'issue_qty': float(issue_qty),
            'issue_qty_formatted': _format_xnt_qty(issue_qty, ing.unit, pack_sz, ing.unpacked_unit, mode='issue', ing_code=ing.code, ing_name=ing.name),
            'issue_val': float(issue_val),
            'issue_val_formatted': f'{issue_val:,.0f}'.replace(',', '.'),
            'adjust_qty': float(adjust_qty),
            'adjust_qty_formatted': _format_xnt_qty(adjust_qty, ing.unit, pack_sz, ing.unpacked_unit, mode='base', ing_code=ing.code, ing_name=ing.name),
            'closing_stock': float(closing_stock),
            'closing_stock_formatted': _format_xnt_qty(closing_stock, ing.unit, pack_sz, ing.unpacked_unit, mode='base', ing_code=ing.code, ing_name=ing.name),
            'closing_val': float(closing_val),
            'closing_val_formatted': f'{closing_val:,.0f}'.replace(',', '.'),
            'minimum_stock': float(ing.minimum_stock),
            'minimum_stock_formatted': f'{ing.minimum_stock:.2f}'.rstrip('0').rstrip('.') if '.' in f'{ing.minimum_stock:.2f}' else f'{ing.minimum_stock:.0f}',
            'is_low_stock': is_low,
        })

    kpis = {
        'total_inventory_value': float(total_inventory_val),
        'total_inventory_value_formatted': f'{total_inventory_val:,.0f}'.replace(',', '.') + ' đ',
        'total_ingredients_count': len(ingredients),
        'low_stock_count': low_stock_count,
        'total_receipt_value': float(total_receipt_val),
        'total_receipt_value_formatted': f'{total_receipt_val:,.0f}'.replace(',', '.') + ' đ',
        'total_sale_value': float(total_sale_val),
        'total_sale_value_formatted': f'{total_sale_val:,.0f}'.replace(',', '.') + ' đ',
        'total_issue_value': float(total_issue_val),
        'total_issue_value_formatted': f'{total_issue_val:,.0f}'.replace(',', '.') + ' đ',
    }

    return report_rows, kpis


@login_required
@inventory_permission_required
def inventory_home(request):
    # Hàm này dùng để: Trang Quản lý Kho hàng & Xuất Nhập Tồn toàn diện (Standalone Page). (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    _ensure_sample_ingredients_exist()
    groups = list(Ingredient.objects.filter(is_active=True).values_list('group', flat=True).distinct().order_by('group'))
    groups = [g for g in groups if g]
    return render(request, 'inventory/pages/home.html', {
        'groups': groups,
        'total_ingredients': Ingredient.objects.filter(is_active=True).count(),
    })


@login_required
@inventory_permission_required
def inventory_dashboard_api(request):
    # Hàm này dùng để: API trả về dữ liệu Báo cáo Xuất Nhập Tồn + KPIs cho AJAX và Modal theo 3 Kho. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    range_type = request.GET.get('range', 'this_month')
    start_str = request.GET.get('start_date')
    end_str = request.GET.get('end_date')
    group = request.GET.get('group', '').strip()
    query = request.GET.get('q', '').strip()
    warehouse = (request.GET.get('warehouse') or request.GET.get('storage_area', '')).strip().lower()
    low_stock_only = request.GET.get('low_stock_only') in ('1', 'true', 'True')

    start_date, end_date, range_label = _parse_filter_date_range(range_type, start_str, end_str)
    report_rows, kpis = _compute_xnt_report(start_date, end_date, group=group, query=query, low_stock_only=low_stock_only, warehouse=warehouse)

    groups = list(Ingredient.objects.filter(is_active=True).values_list('group', flat=True).distinct().order_by('group'))
    groups = [g for g in groups if g]

    # Danh sách tất cả nguyên liệu để tiện tạo phiếu nhập / xuất
    all_ingredients = [{
        'id': ing.id,
        'storage_area': ing.storage_area,
        'storage_area_name': ing.storage_area_display,
        'storage_area_short': ing.storage_area_short,
        'portions_wait': ing.portions_wait_display,
        'code': ing.code,
        'name': ing.name,
        'group': ing.group or '',
        'unit': ing.unit,
        'current_stock': float(ing.current_stock),
        'current_stock_formatted': f'{ing.current_stock:.2f}'.rstrip('0').rstrip('.') if '.' in f'{ing.current_stock:.2f}' else f'{ing.current_stock:.0f}',
        'minimum_stock': float(ing.minimum_stock),
        'average_cost': float(ing.average_cost),
        'cost_formatted': f'{ing.average_cost:,.0f}'.replace(',', '.'),
        'supplier': ing.supplier or '',
    } for ing in Ingredient.objects.filter(is_active=True).order_by('group', 'name')]

    base_ing = Ingredient.objects.filter(is_active=True)
    warehouse_counts = {
        'all': base_ing.count(),
        'fresh': base_ing.filter(storage_area=Ingredient.StorageArea.FRESH).count(),
        'dry': base_ing.filter(storage_area=Ingredient.StorageArea.DRY).count(),
        'beverage': base_ing.filter(storage_area=Ingredient.StorageArea.BEVERAGE).count(),
    }

    return JsonResponse({
        'ok': True,
        'range_label': range_label,
        'start_date_str': start_date.strftime('%Y-%m-%d'),
        'end_date_str': end_date.strftime('%Y-%m-%d'),
        'current_warehouse': warehouse or 'all',
        'warehouse_counts': warehouse_counts,
        'kpis': kpis,
        'report_rows': report_rows,
        'groups': groups,
        'ingredients': all_ingredients,
    })


@login_required
def stock_receipts_api(request):
    # Hàm này dùng để: API Quản lý Phiếu Nhập Kho (Danh sách, Chi tiết, Tạo mới). (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method == 'GET':
        receipt_id = request.GET.get('receipt_id')
        if receipt_id and receipt_id.isdigit():
            receipt = get_object_or_404(StockReceipt.objects.select_related('created_by'), pk=int(receipt_id))
            items = []
            for it in receipt.items.select_related('ingredient'):
                items.append({
                    'item_id': it.id,
                    'ingredient_id': it.ingredient_id,
                    'ingredient_code': it.ingredient.code,
                    'ingredient_name': it.ingredient.name,
                    'unit': it.ingredient.unit,
                    'quantity': float(it.quantity),
                    'quantity_formatted': f'{it.quantity:.2f}'.rstrip('0').rstrip('.') if '.' in f'{it.quantity:.2f}' else f'{it.quantity:.0f}',
                    'unit_cost': float(it.unit_cost),
                    'unit_cost_formatted': f'{it.unit_cost:,.0f}'.replace(',', '.'),
                    'total_cost': float(it.total_cost),
                    'total_cost_formatted': f'{it.total_cost:,.0f}'.replace(',', '.'),
                })
            return JsonResponse({
                'ok': True,
                'receipt': {
                    'id': receipt.id,
                    'receipt_code': receipt.receipt_code,
                    'supplier': receipt.supplier or 'Nhà cung cấp lẻ',
                    'total_amount': float(receipt.total_amount),
                    'total_amount_formatted': f'{receipt.total_amount:,.0f}'.replace(',', '.') + ' đ',
                    'note': receipt.note or '',
                    'status': receipt.status,
                    'status_display': receipt.get_status_display(),
                    'created_by': receipt.created_by.get_full_name() or receipt.created_by.username,
                    'created_at_formatted': timezone.localtime(receipt.created_at).strftime('%d/%m/%Y %H:%M'),
                    'items': items,
                    'items_count': len(items),
                }
            })

        # Danh sách phiếu nhập
        receipts_qs = StockReceipt.objects.select_related('created_by').prefetch_related('items').order_by('-created_at')[:80]
        data = []
        for r in receipts_qs:
            data.append({
                'id': r.id,
                'receipt_code': r.receipt_code,
                'supplier': r.supplier or 'Nhà cung cấp lẻ',
                'total_amount': float(r.total_amount),
                'total_amount_formatted': f'{r.total_amount:,.0f}'.replace(',', '.') + ' đ',
                'items_count': r.items.count(),
                'status': r.status,
                'status_display': r.get_status_display(),
                'created_by': r.created_by.get_full_name() or r.created_by.username,
                'created_at_formatted': timezone.localtime(r.created_at).strftime('%d/%m/%Y %H:%M'),
                'note': r.note or '',
            })
        return JsonResponse({'ok': True, 'receipts': data})

    elif request.method == 'POST':
        try:
            payload = json.loads(request.body) if request.content_type == 'application/json' else request.POST
        except Exception:
            payload = request.POST

        supplier = payload.get('supplier', '').strip()
        note = payload.get('note', '').strip()
        items = payload.get('items', [])

        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []

        if not items:
            return JsonResponse({'ok': False, 'error': 'Vui lòng chọn ít nhất một nguyên liệu nhập kho.'}, status=400)

        try:
            receipt = create_and_confirm_receipt(
                user=request.user,
                supplier=supplier,
                note=note,
                items_data=items,
                request=request,
            )
            return JsonResponse({
                'ok': True,
                'message': f'Đã lập và xác nhận phiếu nhập kho số {receipt.receipt_code} thành công!',
                'receipt_id': receipt.id,
                'receipt_code': receipt.receipt_code,
            })
        except ValidationError as e:
            return JsonResponse({'ok': False, 'error': str(e.message if hasattr(e, 'message') else e)}, status=400)
        except Exception as e:
            return JsonResponse({'ok': False, 'error': f'Lỗi khi nhập kho: {str(e)}'}, status=500)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
def stock_issues_api(request):
    # Hàm này dùng để: API Quản lý Phiếu Xuất Kho (Danh sách, Chi tiết, Tạo mới). (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method == 'GET':
        issue_id = request.GET.get('issue_id')
        if issue_id and issue_id.isdigit():
            issue = get_object_or_404(StockIssue.objects.select_related('created_by'), pk=int(issue_id))
            items = []
            for it in issue.items.select_related('ingredient'):
                items.append({
                    'item_id': it.id,
                    'ingredient_id': it.ingredient_id,
                    'ingredient_code': it.ingredient.code,
                    'ingredient_name': it.ingredient.name,
                    'unit': it.ingredient.unit,
                    'quantity': float(it.quantity),
                    'quantity_formatted': f'{it.quantity:.2f}'.rstrip('0').rstrip('.') if '.' in f'{it.quantity:.2f}' else f'{it.quantity:.0f}',
                    'unit_cost': float(it.unit_cost),
                    'unit_cost_formatted': f'{it.unit_cost:,.0f}'.replace(',', '.'),
                    'total_cost': float(it.total_cost),
                    'total_cost_formatted': f'{it.total_cost:,.0f}'.replace(',', '.'),
                })
            return JsonResponse({
                'ok': True,
                'issue': {
                    'id': issue.id,
                    'issue_code': issue.issue_code,
                    'issue_type': issue.issue_type,
                    'issue_type_display': issue.get_issue_type_display(),
                    'receiver': issue.receiver or '-',
                    'total_amount': float(issue.total_amount),
                    'total_amount_formatted': f'{issue.total_amount:,.0f}'.replace(',', '.') + ' đ',
                    'note': issue.note or '',
                    'status': issue.status,
                    'status_display': issue.get_status_display(),
                    'created_by': issue.created_by.get_full_name() or issue.created_by.username,
                    'created_at_formatted': timezone.localtime(issue.created_at).strftime('%d/%m/%Y %H:%M'),
                    'items': items,
                    'items_count': len(items),
                }
            })

        # Danh sách phiếu xuất
        issues_qs = StockIssue.objects.select_related('created_by').prefetch_related('items').order_by('-created_at')[:80]
        data = []
        for issue in issues_qs:
            data.append({
                'id': issue.id,
                'issue_code': issue.issue_code,
                'issue_type': issue.issue_type,
                'issue_type_display': issue.get_issue_type_display(),
                'receiver': issue.receiver or '-',
                'total_amount': float(issue.total_amount),
                'total_amount_formatted': f'{issue.total_amount:,.0f}'.replace(',', '.') + ' đ',
                'items_count': issue.items.count(),
                'status': issue.status,
                'status_display': issue.get_status_display(),
                'created_by': issue.created_by.get_full_name() or issue.created_by.username,
                'created_at_formatted': timezone.localtime(issue.created_at).strftime('%d/%m/%Y %H:%M'),
                'note': issue.note or '',
            })
        return JsonResponse({'ok': True, 'issues': data})

    elif request.method == 'POST':
        try:
            payload = json.loads(request.body) if request.content_type == 'application/json' else request.POST
        except Exception:
            payload = request.POST

        issue_type = payload.get('issue_type', StockIssue.IssueType.MANUAL).strip()
        receiver = payload.get('receiver', '').strip()
        note = payload.get('note', '').strip()
        items = payload.get('items', [])

        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []

        if not items:
            return JsonResponse({'ok': False, 'error': 'Vui lòng chọn ít nhất một nguyên liệu để xuất kho.'}, status=400)

        try:
            issue = create_and_confirm_issue(
                user=request.user,
                issue_type=issue_type,
                receiver=receiver,
                note=note,
                items_data=items,
                request=request,
            )
            return JsonResponse({
                'ok': True,
                'message': f'Đã lập và xác nhận phiếu xuất kho số {issue.issue_code} thành công!',
                'issue_id': issue.id,
                'issue_code': issue.issue_code,
            })
        except ValidationError as e:
            return JsonResponse({'ok': False, 'error': str(e.message if hasattr(e, 'message') else e)}, status=400)
        except Exception as e:
            return JsonResponse({'ok': False, 'error': f'Lỗi khi xuất kho: {str(e)}'}, status=500)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
def stock_adjustments_api(request):
    # Hàm này dùng để: API Kiểm kê kho & Cân đối điều chỉnh tồn. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method == 'GET':
        adjustments_qs = StockAdjustment.objects.select_related('created_by').prefetch_related('items__ingredient').order_by('-created_at')[:50]
        data = []
        for adj in adjustments_qs:
            items = []
            for it in adj.items.all():
                items.append({
                    'ingredient_name': it.ingredient.name,
                    'unit': it.ingredient.unit,
                    'system_stock': float(it.system_stock),
                    'actual_stock': float(it.actual_stock),
                    'diff_quantity': float(it.diff_quantity),
                    'diff_amount': float(it.diff_amount),
                    'diff_amount_formatted': f'{it.diff_amount:,.0f}'.replace(',', '.'),
                })
            data.append({
                'id': adj.id,
                'adjustment_code': adj.adjustment_code,
                'note': adj.note or '',
                'total_diff_amount': float(adj.total_diff_amount),
                'total_diff_amount_formatted': f'{adj.total_diff_amount:,.0f}'.replace(',', '.') + ' đ',
                'items_count': len(items),
                'items': items,
                'created_by': adj.created_by.get_full_name() or adj.created_by.username,
                'created_at_formatted': timezone.localtime(adj.created_at).strftime('%d/%m/%Y %H:%M'),
            })
        return JsonResponse({'ok': True, 'adjustments': data})

    elif request.method == 'POST':
        try:
            payload = json.loads(request.body) if request.content_type == 'application/json' else request.POST
        except Exception:
            payload = request.POST

        note = payload.get('note', '').strip()
        items = payload.get('items', [])

        if isinstance(items, str):
            try:
                items = json.loads(items)
            except Exception:
                items = []

        if not items:
            return JsonResponse({'ok': False, 'error': 'Vui lòng nhập số liệu kiểm kê thực tế.'}, status=400)

        try:
            adj = create_and_confirm_adjustment(
                user=request.user,
                note=note,
                items_data=items,
                request=request,
            )
            return JsonResponse({
                'ok': True,
                'message': f'Đã cân đối và cập nhật tồn kho theo phiếu kiểm kê số {adj.adjustment_code} thành công!',
                'adjustment_id': adj.id,
                'adjustment_code': adj.adjustment_code,
            })
        except ValidationError as e:
            return JsonResponse({'ok': False, 'error': str(e.message if hasattr(e, 'message') else e)}, status=400)
        except Exception as e:
            return JsonResponse({'ok': False, 'error': f'Lỗi khi cân đối kho: {str(e)}'}, status=500)

    return JsonResponse({'error': 'Method not allowed'}, status=405)


@login_required
def stock_ledger_api(request):
    # Hàm này dùng để: API Sổ chi tiết thẻ kho (Lịch sử biến động xuất / nhập / bán / điều chỉnh). (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    ingredient_id = request.GET.get('ingredient_id')
    tx_type = request.GET.get('type')
    range_type = request.GET.get('range', 'this_month')
    start_str = request.GET.get('start_date')
    end_str = request.GET.get('end_date')

    start_date, end_date, _ = _parse_filter_date_range(range_type, start_str, end_str)

    qs = StockTransaction.objects.select_related('ingredient', 'created_by').filter(
        created_at__gte=start_date,
        created_at__lte=end_date,
    )

    if ingredient_id and ingredient_id.isdigit():
        qs = qs.filter(ingredient_id=int(ingredient_id))
    if tx_type:
        qs = qs.filter(transaction_type=tx_type)

    txs = list(qs.order_by('-created_at')[:200])

    # Nạp sẵn Định lượng nguyên liệu (RecipeItem) và Mã hóa đơn thanh toán (Invoice.invoice_code) theo các đơn hàng xuất bán
    from sales.models import Invoice, OrderItem
    from inventory.models import RecipeItem
    sale_order_ids = {
        tx.reference_id for tx in txs
        if (
            tx.transaction_type in (StockTransaction.TransactionType.SALE, StockTransaction.TransactionType.RESTORE)
            or tx.reference_type == 'auto_unpack'
        ) and tx.reference_id
    }
    order_invoice_map = {}
    order_recipe_map = {}  # (order_id, ingredient_id) -> {'units': {unit: qty}, 'dishes': [str]}
    if sale_order_ids:
        order_invoice_map = dict(
            Invoice.objects.filter(order_id__in=sale_order_ids).values_list('order_id', 'invoice_code')
        )
        order_items = list(OrderItem.objects.filter(order_id__in=sale_order_ids).select_related('product'))
        product_ids = {oi.product_id for oi in order_items}
        recipe_by_product = {}
        if product_ids:
            for ri in RecipeItem.objects.filter(recipe__product_id__in=product_ids).select_related('recipe'):
                recipe_by_product.setdefault(ri.recipe.product_id, []).append(ri)
        for oi in order_items:
            for ri in recipe_by_product.get(oi.product_id, []):
                key = (oi.order_id, ri.ingredient_id)
                bucket = order_recipe_map.setdefault(key, {'units': {}, 'dishes': []})
                u_key = (ri.unit or '').strip() or ri.ingredient.unit
                used_q = float(ri.quantity) * float(oi.quantity)
                bucket['units'][u_key] = bucket['units'].get(u_key, 0.0) + used_q
                oi_q_str = f'{float(oi.quantity):g}'
                dish_tag = f'{oi.product.name} x{oi_q_str}'
                if dish_tag not in bucket['dishes']:
                    bucket['dishes'].append(dish_tag)

    def _fmt_recipe_num(val):
        if abs(val - round(val)) <= 1e-6:
            return str(int(round(val)))
        return f'{val:.2f}'.rstrip('0').rstrip('.')

    def _format_prep_balance(prep_val, ing_obj):
        psz_f = float(ing_obj.pack_size or 1)
        u_str = (ing_obj.unit or '').strip()
        u_low = u_str.lower()
        sub_str = (ing_obj.unpacked_unit or '').strip()
        sub_low = sub_str.lower()
        if psz_f <= 1 or not sub_str or sub_low == u_low:
            return ''
        pv = max(0.0, float(prep_val or 0))
        if pv < 1e-4:
            return f'0 {sub_str}'
        if u_low in ('kg', 'lít', 'lit', 'l') and sub_low == 'phần':
            base_u = pv / psz_f
            small_u = 'g' if u_low == 'kg' else 'ml'
            small_val = max(1, int(round(base_u * 1000)))
            if abs(pv - round(pv)) <= 0.02 and pv >= 0.98:
                p_int = int(round(pv))
                if base_u < 1:
                    return f'{p_int} phần ({small_val} {small_u})'
                b_fmt = f'{base_u:.2f}'.rstrip('0').rstrip('.')
                return f'{p_int} phần ({b_fmt} {u_str})'
            if base_u < 1:
                return f'{small_val} {small_u}'
            whole_b = int(base_u)
            rem_s = int(round((base_u - whole_b) * 1000))
            return f'{whole_b} {u_str} {rem_s} {small_u}' if rem_s > 0 else f'{whole_b} {u_str}'
        if abs(pv - round(pv)) <= 0.02 and pv >= 0.98:
            return f'{int(round(pv))} {sub_str}'
        whole_sub = int(pv)
        frac_sub = pv - whole_sub
        frac_fmt = _format_xnt_qty(frac_sub / psz_f, u_str, psz_f, sub_str, mode='sale', ing_code=ing_obj.code, ing_name=ing_obj.name)
        if whole_sub >= 1:
            return f'{whole_sub} {sub_str} {frac_fmt}'
        return frac_fmt

    # Khôi phục số dư suất chờ bán cho các giao dịch lịch sử chưa lưu prep_balance_after
    inferred_prep_by_tx = {}
    missing_prep_ing_ids = {tx.ingredient_id for tx in txs if tx.prep_balance_after is None}
    if missing_prep_ing_ids:
        latest_tx_time_by_ing = {}
        for tx in txs:
            if tx.ingredient_id in missing_prep_ing_ids:
                if tx.ingredient_id not in latest_tx_time_by_ing:
                    latest_tx_time_by_ing[tx.ingredient_id] = tx.created_at
        min_time = min(tx.created_at for tx in txs if tx.ingredient_id in missing_prep_ing_ids)
        recent_all = list(
            StockTransaction.objects.filter(
                ingredient_id__in=missing_prep_ing_ids,
                created_at__gte=min_time,
            ).select_related('ingredient').order_by('-created_at', '-id')
        )
        running_prep = {}
        for rtx in recent_all:
            iid = rtx.ingredient_id
            ing_r = rtx.ingredient
            psz_r = ing_r.pack_size if ing_r.pack_size and ing_r.pack_size > 0 else Decimal('1')
            if iid not in running_prep:
                running_prep[iid] = ing_r.prep_stock or Decimal('0')
            if rtx.prep_balance_after is not None:
                running_prep[iid] = rtx.prep_balance_after
                inferred_prep_by_tx[rtx.id] = rtx.prep_balance_after
            else:
                inferred_prep_by_tx[rtx.id] = max(Decimal('0'), running_prep[iid])
            # Lùi ngược biến động prep_stock trước giao dịch rtx
            delta_prep = Decimal('0')
            note_low = (rtx.note or '').lower()
            if rtx.transaction_type == StockTransaction.TransactionType.SALE and rtx.reference_type == 'order_prep':
                delta_prep = -(abs(rtx.quantity) * psz_r)
            elif rtx.transaction_type == StockTransaction.TransactionType.RESTORE and rtx.reference_type == 'order_prep':
                delta_prep = abs(rtx.quantity) * psz_r
            elif rtx.transaction_type == StockTransaction.TransactionType.ISSUE and (rtx.reference_type == 'auto_unpack' or 'chờ bán' in note_low or 'xuất tách' in note_low):
                delta_prep = abs(rtx.quantity) * psz_r
            elif rtx.reference_type == 'return_prep':
                delta_prep = -(abs(rtx.quantity) * psz_r)
            running_prep[iid] = max(Decimal('0'), running_prep[iid] - delta_prep)

    data = []
    for tx in txs:
        ing = tx.ingredient
        pack_sz = ing.pack_size or Decimal('1')
        tx_mode = 'sale' if tx.transaction_type in ('sale', 'restore') else ('issue' if tx.transaction_type == 'issue' else 'base')

        recipe_info = order_recipe_map.get((tx.reference_id, tx.ingredient_id)) if tx.reference_id else None
        if recipe_info and recipe_info['units'] and tx.transaction_type in (StockTransaction.TransactionType.SALE, StockTransaction.TransactionType.RESTORE):
            parts = [f'{_fmt_recipe_num(q)} {u}' for u, q in recipe_info['units'].items() if q > 0]
            qty_abs_fmt = ' + '.join(parts) if parts else _format_xnt_qty(abs(tx.quantity), ing.unit, pack_sz, ing.unpacked_unit, mode=tx_mode, ing_code=ing.code, ing_name=ing.name)
            dishes_str = ', '.join(recipe_info['dishes'][:2])
            if len(recipe_info['dishes']) > 2:
                dishes_str += f" (+{len(recipe_info['dishes']) - 2} món)"
        else:
            qty_abs_fmt = _format_xnt_qty(abs(tx.quantity), ing.unit, pack_sz, ing.unpacked_unit, mode=tx_mode, ing_code=ing.code, ing_name=ing.name)
            dishes_str = ''

        if tx.quantity > 0:
            qty_fmt = f'+{qty_abs_fmt}'
        elif tx.quantity < 0:
            qty_fmt = f'-{qty_abs_fmt}'
        else:
            qty_fmt = '0'

        main_bal_fmt = (
            _format_xnt_qty(tx.balance_after, ing.unit, pack_sz, ing.unpacked_unit, mode='base', ing_code=ing.code, ing_name=ing.name)
            if (tx.balance_after and tx.balance_after > 0)
            else f'0 {ing.unit}'
        )
        prep_val = tx.prep_balance_after if tx.prep_balance_after is not None else inferred_prep_by_tx.get(tx.id, ing.prep_stock or Decimal('0'))
        prep_bal_fmt = _format_prep_balance(prep_val, ing)
        bal_fmt = f'Chờ bán: {prep_bal_fmt} | Kho tổng: {main_bal_fmt}' if prep_bal_fmt else f'Kho tổng: {main_bal_fmt}'
        raw_note = (tx.note or '').strip()
        display_note = raw_note
        inv_code = order_invoice_map.get(tx.reference_id) if tx.reference_id else None

        if tx.transaction_type == StockTransaction.TransactionType.SALE:
            import re
            if inv_code:
                order_part = f'HĐ #{inv_code}'
            else:
                hd_match = re.search(r'(HĐ\s*#[A-Za-z0-9_-]+)', raw_note, re.IGNORECASE)
                order_match = re.search(r'(đơn\s*#\d+)', raw_note, re.IGNORECASE)
                order_part = (
                    hd_match.group(1) if hd_match
                    else (order_match.group(1) if order_match else (f'đơn #{tx.reference_id}' if tx.reference_id else ''))
                )
            ctx_parts = [p for p in (order_part, dishes_str) if p]
            ctx_label = f" ({' - '.join(ctx_parts)})" if ctx_parts else ''
            display_note = f'Xuất bán{ctx_label}: đã bán {qty_abs_fmt} ({bal_fmt})'
        elif tx.transaction_type == StockTransaction.TransactionType.RESTORE and inv_code:
            import re
            display_note = re.sub(r'đơn\s*#\d+', f'HĐ #{inv_code}', display_note, flags=re.IGNORECASE)
        elif tx.reference_type == 'auto_unpack' and inv_code and f'HĐ #{inv_code}' not in display_note:
            import re
            if re.search(r'đơn\s*#\d+', display_note, flags=re.IGNORECASE):
                display_note = re.sub(r'đơn\s*#\d+', f'HĐ #{inv_code}', display_note, flags=re.IGNORECASE)
            else:
                display_note = f'{display_note} (HĐ #{inv_code})'
        elif tx.transaction_type in (
            StockTransaction.TransactionType.RECEIPT,
            StockTransaction.TransactionType.ISSUE,
            StockTransaction.TransactionType.INCREASE,
            StockTransaction.TransactionType.DECREASE,
        ) and not display_note:
            before_stock = tx.balance_after - tx.quantity
            before_fmt = _format_xnt_qty(before_stock, ing.unit, pack_sz, ing.unpacked_unit, mode='base')
            display_note = f'Trước GD: {before_fmt} → Sau GD: {bal_fmt}'

        data.append({
            'id': tx.id,
            'ingredient_id': tx.ingredient_id,
            'ingredient_code': ing.code,
            'ingredient_name': ing.name,
            'unit': ing.unit,
            'transaction_type': tx.transaction_type,
            'transaction_type_display': tx.get_transaction_type_display(),
            'quantity': float(tx.quantity),
            'quantity_formatted': qty_fmt,
            'unit_cost': float(tx.unit_cost),
            'unit_cost_formatted': f'{tx.unit_cost:,.0f}'.replace(',', '.'),
            'balance_after': float(tx.balance_after),
            'balance_after_formatted': bal_fmt,
            'main_balance_after_formatted': main_bal_fmt,
            'prep_balance_after': float(prep_val) if prep_val is not None else 0.0,
            'prep_balance_after_formatted': prep_bal_fmt,
            'reference_type': tx.reference_type or '',
            'reference_id': tx.reference_id,
            'note': display_note,
            'created_by': tx.created_by.get_full_name() or tx.created_by.username,
            'created_at_formatted': timezone.localtime(tx.created_at).strftime('%d/%m/%Y %H:%M'),
        })

    return JsonResponse({'ok': True, 'transactions': data})


@login_required
def stock_export_excel(request):
    # Hàm này dùng để: Xuất Báo cáo Xuất - Nhập - Tồn ra file Excel CSV UTF-8 với BOM. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    range_type = request.GET.get('range', 'this_month')
    start_str = request.GET.get('start_date')
    end_str = request.GET.get('end_date')
    group = request.GET.get('group', '').strip()
    query = request.GET.get('q', '').strip()
    low_stock_only = request.GET.get('low_stock_only') in ('1', 'true', 'True')

    start_date, end_date, range_label = _parse_filter_date_range(range_type, start_str, end_str)
    report_rows, kpis = _compute_xnt_report(start_date, end_date, group=group, query=query, low_stock_only=low_stock_only)

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="Bao_cao_Xuat_Nhap_Ton_{start_date.strftime("%Y%m%d")}_{end_date.strftime("%Y%m%d")}.csv"'
    response.write('\ufeff')

    writer = csv.writer(response)
    writer.writerow(['MIXFOOD POS - BÁO CÁO XUẤT NHẬP TỒN KHO'])
    writer.writerow([f'Khoảng thời gian: {range_label}'])
    writer.writerow([f'Tổng giá trị tồn kho: {kpis["total_inventory_value_formatted"]}', f'Tổng số mặt hàng: {kpis["total_ingredients_count"]}', f'Cảnh báo tồn thấp: {kpis["low_stock_count"]}'])
    writer.writerow([])

    writer.writerow([
        'Mã hàng', 'Tên nguyên liệu / mặt hàng', 'Nhóm', 'ĐVT', 'Đơn giá vốn (đ)',
        'Tồn đầu kỳ', 'Giá trị đầu kỳ (đ)',
        'Nhập trong kỳ', 'Giá trị nhập (đ)',
        'Xuất bán hàng', 'Giá trị xuất bán (đ)',
        'Xuất khác/hủy', 'Giá trị xuất khác (đ)',
        'Điều chỉnh (+/-)',
        'Tồn cuối kỳ', 'Giá trị tồn cuối (đ)',
        'Tồn tối thiểu', 'Trạng thái'
    ])

    for r in report_rows:
        status_str = 'CẢNH BÁO TỒN THẤP' if r['is_low_stock'] else 'Bình thường'
        writer.writerow([
            r['code'], r['name'], r['group'], r['unit'], int(r['average_cost']),
            r['opening_stock_formatted'], int(r['opening_val']),
            r['receipt_qty_formatted'], int(r['receipt_val']),
            r['sale_qty_formatted'], int(r['sale_val']),
            r['issue_qty_formatted'], int(r['issue_val']),
            r['adjust_qty_formatted'],
            r['closing_stock_formatted'], int(r['closing_val']),
            r['minimum_stock_formatted'], status_str
        ])

    return response


# ==============================================================================
# CÔNG THỨC MÓN / RECIPES (BOM) - GIỮ NGUYÊN 100%
# ==============================================================================

@login_required
@inventory_permission_required
def recipe_list(request):
    # Hàm này dùng để: Trang Quản lý Định lượng nguyên liệu (Recipes / BOM). (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    categories = Category.objects.filter(is_active=True).order_by('display_order', 'name')
    products = Product.objects.filter(is_active=True).select_related('category', 'recipe').prefetch_related('recipe__items__ingredient').order_by('category__display_order', 'name')
    ingredients = Ingredient.objects.filter(is_active=True).order_by('group', 'name')

    return render(request, 'inventory/pages/recipes.html', {
        'categories': categories,
        'products': products,
        'ingredients': ingredients,
        'total_products': products.count(),
    })


@login_required
@inventory_permission_required
def recipe_data_api(request):
    # Hàm này dùng để: API trả về danh sách món và chi tiết định lượng cho Modal POS và AJAX. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    product_id = request.GET.get('product_id')
    category_id = request.GET.get('category_id')
    query = request.GET.get('q', '').strip()

    categories = Category.objects.filter(is_active=True).order_by('display_order', 'name')
    products_qs = Product.objects.filter(is_active=True).select_related('category', 'recipe').prefetch_related('recipe__items__ingredient')

    if category_id and category_id.isdigit():
        products_qs = products_qs.filter(category_id=int(category_id))
    if query:
        products_qs = products_qs.filter(Q(code__icontains=query) | Q(name__icontains=query))

    products_qs = products_qs.order_by('category__display_order', 'name')

    products_data = []
    for p in products_qs:
        recipe = getattr(p, 'recipe', None)
        has_recipe = recipe is not None and recipe.is_active and recipe.items.exists()
        items_count = recipe.items.count() if (recipe and recipe.is_active) else 0

        price = float(p.price)
        cost = float(p.cost_price)
        profit = price - cost
        margin_pct = round((profit / price * 100), 1) if price > 0 else 0

        products_data.append({
            'id': p.id,
            'code': p.code,
            'name': p.name,
            'category_id': p.category_id,
            'category_name': p.category.name,
            'unit': p.unit,
            'price': price,
            'price_formatted': f'{p.price:,.0f}'.replace(',', '.'),
            'cost_price': cost,
            'cost_price_formatted': f'{p.cost_price:,.0f}'.replace(',', '.'),
            'profit': profit,
            'profit_formatted': f'{profit:,.0f}'.replace(',', '.'),
            'margin_pct': margin_pct,
            'has_recipe': has_recipe,
            'items_count': items_count,
        })

    selected_recipe_data = None
    if product_id and product_id.isdigit():
        selected_product = Product.objects.filter(pk=int(product_id), is_active=True).select_related('recipe', 'category').first()
        if selected_product:
            recipe, _ = Recipe.objects.get_or_create(
                product=selected_product,
                defaults={'is_active': True, 'description': f'Công thức món {selected_product.name}'}
            )
            items_qs = recipe.items.select_related('ingredient').filter(ingredient__is_active=True).order_by('ingredient__group', 'ingredient__name')

            items_list = []
            total_cost = Decimal(0)
            for it in items_qs:
                line_cost = calculate_recipe_item_cost(it.ingredient, it.quantity, it.unit)
                total_cost += line_cost
                items_list.append({
                    'item_id': it.id,
                    'ingredient_id': it.ingredient_id,
                    'ingredient_code': it.ingredient.code,
                    'ingredient_name': it.ingredient.name,
                    'ingredient_group': it.ingredient.group or '',
                    'quantity': float(it.quantity),
                    'quantity_formatted': f'{it.quantity:.3f}'.rstrip('0').rstrip('.') if '.' in f'{it.quantity}' else f'{it.quantity}',
                    'unit': it.unit,
                    'unit_cost': float(it.ingredient.average_cost),
                    'unit_cost_formatted': f'{it.ingredient.average_cost:,.0f}'.replace(',', '.'),
                    'total_cost': float(line_cost),
                    'total_cost_formatted': f'{line_cost:,.0f}'.replace(',', '.'),
                })

            if selected_product.cost_price != total_cost:
                selected_product.cost_price = total_cost
                selected_product.save(update_fields=('cost_price', 'updated_at'))

            price = float(selected_product.price)
            cost = float(total_cost)
            profit = price - cost
            margin_pct = round((profit / price * 100), 1) if price > 0 else 0

            selected_recipe_data = {
                'product_id': selected_product.id,
                'product_code': selected_product.code,
                'product_name': selected_product.name,
                'product_unit': selected_product.unit,
                'category_name': selected_product.category.name,
                'price': price,
                'price_formatted': f'{selected_product.price:,.0f}'.replace(',', '.'),
                'total_cost': cost,
                'total_cost_formatted': f'{cost:,.0f}'.replace(',', '.'),
                'profit': profit,
                'profit_formatted': f'{profit:,.0f}'.replace(',', '.'),
                'margin_pct': margin_pct,
                'description': recipe.description,
                'items': items_list,
            }

    ingredients_qs = Ingredient.objects.filter(is_active=True).order_by('storage_area', 'group', 'name')
    ingredients_data = [{
        'id': ing.id,
        'storage_area': ing.storage_area,
        'storage_area_name': ing.storage_area_display,
        'storage_area_short': ing.storage_area_short,
        'portions_wait': ing.portions_wait_display,
        'group': ing.group or '',
        'code': ing.code,
        'name': ing.name,
        'unit': ing.unit,
        'average_cost': float(ing.average_cost),
        'cost_formatted': f'{ing.average_cost:,.0f}'.replace(',', '.'),
        'current_stock_formatted': f'{ing.current_stock:.3f}',
    } for ing in ingredients_qs]

    categories_data = [{
        'id': c.id,
        'name': c.name,
    } for c in categories]

    base_ing = Ingredient.objects.filter(is_active=True)
    warehouse_counts = {
        'all': base_ing.count(),
        'fresh': base_ing.filter(storage_area=Ingredient.StorageArea.FRESH).count(),
        'dry': base_ing.filter(storage_area=Ingredient.StorageArea.DRY).count(),
        'beverage': base_ing.filter(storage_area=Ingredient.StorageArea.BEVERAGE).count(),
    }
    return JsonResponse({
        'products': products_data,
        'selected_recipe': selected_recipe_data,
        'ingredients': ingredients_data,
        'categories': categories_data,
        'warehouse_counts': warehouse_counts,
        'total_products': len(products_data),
    })


@login_required
@inventory_permission_required
def recipe_save_item_api(request):
    # Hàm này dùng để: Thêm hoặc sửa nguyên liệu trong công thức của món. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method != 'POST':
        return JsonResponse({'error': 'Phương thức không hợp lệ.'}, status=405)

    try:
        data = json.loads(request.body) if request.content_type == 'application/json' else request.POST
    except Exception:
        data = request.POST

    product_id = data.get('product_id')
    ingredient_id = data.get('ingredient_id')
    quantity_raw = str(data.get('quantity', 0)).replace(',', '.')
    unit = data.get('unit', '').strip()

    if not product_id or not str(product_id).isdigit():
        return JsonResponse({'error': 'Vui lòng chọn món ăn.'}, status=400)
    if not ingredient_id or not str(ingredient_id).isdigit():
        return JsonResponse({'error': 'Vui lòng chọn nguyên liệu.'}, status=400)

    try:
        quantity = Decimal(quantity_raw)
        if quantity <= 0:
            return JsonResponse({'error': 'Định lượng phải lớn hơn 0.'}, status=400)
    except Exception:
        return JsonResponse({'error': 'Định lượng không hợp lệ.'}, status=400)

    product = get_object_or_404(Product, pk=int(product_id))
    ingredient = get_object_or_404(Ingredient, pk=int(ingredient_id))

    if not unit:
        unit = ingredient.unit

    recipe, _ = Recipe.objects.get_or_create(
        product=product,
        defaults={'is_active': True, 'description': f'Công thức cho {product.name}'}
    )
    recipe.is_active = True
    recipe.save(update_fields=('is_active', 'updated_at'))

    recipe_item, created = RecipeItem.objects.update_or_create(
        recipe=recipe,
        ingredient=ingredient,
        defaults={'quantity': quantity, 'unit': unit}
    )

    new_cost = update_product_cost_from_recipe(product)

    return JsonResponse({
        'success': True,
        'message': f'Đã cập nhật nguyên liệu "{ingredient.name}" vào công thức.',
        'item': {
            'item_id': recipe_item.id,
            'ingredient_id': ingredient.id,
            'ingredient_code': ingredient.code,
            'ingredient_name': ingredient.name,
            'quantity': float(recipe_item.quantity),
            'unit': recipe_item.unit,
            'unit_cost': float(ingredient.average_cost),
            'unit_cost_formatted': f'{ingredient.average_cost:,.0f}'.replace(',', '.'),
            'total_cost': float(calculate_recipe_item_cost(ingredient, recipe_item.quantity, recipe_item.unit)),
            'total_cost_formatted': f'{calculate_recipe_item_cost(ingredient, recipe_item.quantity, recipe_item.unit):,.0f}'.replace(',', '.'),
        },
        'new_cost_price': float(new_cost),
        'new_cost_price_formatted': f'{new_cost:,.0f}'.replace(',', '.'),
    })


@login_required
@inventory_permission_required
def recipe_delete_item_api(request, pk):
    # Hàm này dùng để: Xóa 1 nguyên liệu khỏi công thức. (Input: request, pk; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method != 'POST':
        return JsonResponse({'error': 'Phương thức không hợp lệ.'}, status=405)

    recipe_item = get_object_or_404(RecipeItem, pk=pk)
    product = recipe_item.recipe.product
    ing_name = recipe_item.ingredient.name

    recipe_item.delete()

    new_cost = update_product_cost_from_recipe(product)

    return JsonResponse({
        'success': True,
        'message': f'Đã xóa nguyên liệu "{ing_name}" khỏi công thức.',
        'new_cost_price': float(new_cost),
        'new_cost_price_formatted': f'{new_cost:,.0f}'.replace(',', '.'),
    })


@login_required
@inventory_permission_required
def recipe_delete_recipe_api(request, product_id):
    # Hàm này dùng để: Xóa toàn bộ công thức định lượng của món ăn. (Input: request, product_id; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method != 'POST':
        return JsonResponse({'error': 'Phương thức không hợp lệ.'}, status=405)

    product = get_object_or_404(Product, pk=product_id)
    recipe = getattr(product, 'recipe', None)
    if recipe:
        recipe.items.all().delete()
        recipe.is_active = False
        recipe.save(update_fields=('is_active', 'updated_at'))

    product.cost_price = Decimal(0)
    product.save(update_fields=('cost_price', 'updated_at'))

    return JsonResponse({
        'success': True,
        'message': f'Đã xóa công thức định lượng của món "{product.name}".',
    })


@login_required
def recipe_copy_api(request):
    # Hàm này dùng để: Sao chép toàn bộ nguyên liệu định lượng từ món nguồn sang món đích. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method != 'POST':
        return JsonResponse({'error': 'Phương thức không hợp lệ.'}, status=405)

    try:
        data = json.loads(request.body) if request.content_type == 'application/json' else request.POST
    except Exception:
        data = request.POST

    from_product_id = data.get('from_product_id')
    to_product_id = data.get('to_product_id')

    if not from_product_id or not to_product_id:
        return JsonResponse({'error': 'Vui lòng chọn món nguồn và món đích.'}, status=400)

    from_prod = get_object_or_404(Product, pk=int(from_product_id))
    to_prod = get_object_or_404(Product, pk=int(to_product_id))

    from_recipe = getattr(from_prod, 'recipe', None)
    if not from_recipe or not from_recipe.items.exists():
        return JsonResponse({'error': f'Món "{from_prod.name}" chưa có công thức định lượng để sao chép.'}, status=400)

    to_recipe, _ = Recipe.objects.get_or_create(
        product=to_prod,
        defaults={'is_active': True, 'description': f'Công thức cho {to_prod.name}'}
    )
    to_recipe.is_active = True
    to_recipe.save(update_fields=('is_active', 'updated_at'))

    copied_count = 0
    for item in from_recipe.items.all():
        RecipeItem.objects.update_or_create(
            recipe=to_recipe,
            ingredient=item.ingredient,
            defaults={'quantity': item.quantity, 'unit': item.unit}
        )
        copied_count += 1

    new_cost = update_product_cost_from_recipe(to_prod)

    return JsonResponse({
        'success': True,
        'message': f'Đã sao chép thành công {copied_count} nguyên liệu từ "{from_prod.name}" sang "{to_prod.name}".',
        'copied_count': copied_count,
        'new_cost_price': float(new_cost),
        'new_cost_price_formatted': f'{new_cost:,.0f}'.replace(',', '.')
    })


@login_required
def recipe_export_excel(request):
    # Hàm này dùng để: Xuất danh sách công thức định lượng ra file Excel CSV UTF-8 với BOM. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="dinh_luong_nguyen_lieu_mixfood.csv"'
    response.write('\ufeff')

    writer = csv.writer(response)
    writer.writerow([
        'Mã món', 'Tên món', 'Danh mục', 'ĐVT món', 'Đơn giá bán (đ)',
        'Giá vốn món (đ)', 'Mã nguyên liệu', 'Tên nguyên liệu', 'Định lượng',
        'ĐVT nguyên liệu', 'Đơn giá vốn NL (đ)', 'Thành tiền vốn NL (đ)'
    ])

    recipes = Recipe.objects.filter(is_active=True).select_related('product__category').prefetch_related('items__ingredient').order_by('product__category__display_order', 'product__name')

    for r in recipes:
        p = r.product
        items = list(r.items.select_related('ingredient').all())
        if not items:
            writer.writerow([
                p.code, p.name, p.category.name, p.unit, int(p.price),
                int(p.cost_price), '', '', '', '', '', ''
            ])
        else:
            for item in items:
                ing = item.ingredient
                line_cost = item.quantity * ing.average_cost
                writer.writerow([
                    p.code, p.name, p.category.name, p.unit, int(p.price),
                    int(p.cost_price), ing.code, ing.name, f'{item.quantity:.3f}',
                    item.unit, int(ing.average_cost), int(line_cost)
                ])

    return response


@login_required
def recipe_import_excel(request):
    # Hàm này dùng để: Nhập công thức định lượng từ file Excel CSV hoặc nội dung dán. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method != 'POST':
        return JsonResponse({'error': 'Phương thức không hợp lệ.'}, status=405)

    csv_file = request.FILES.get('file')
    csv_text = request.POST.get('csv_text', '').strip()

    lines = []
    if csv_file:
        content = csv_file.read().decode('utf-8-sig', errors='ignore')
        lines = content.splitlines()
    elif csv_text:
        lines = csv_text.splitlines()
    else:
        return JsonResponse({'error': 'Vui lòng tải lên file CSV hoặc dán dữ liệu công thức.'}, status=400)

    if not lines:
        return JsonResponse({'error': 'Dữ liệu nhập rỗng.'}, status=400)

    sample = lines[0]
    delimiter = '\t' if '\t' in sample else (',' if ',' in sample else ';')
    reader = csv.reader(lines, delimiter=delimiter)

    imported_count = 0
    header_skipped = False
    affected_products = set()

    for row in reader:
        if not row or not any(row):
            continue
        row_str = ''.join(row)
        if not header_skipped and ('Mã món' in row_str or 'Tên món' in row_str or 'Nguyên liệu' in row_str or 'Định lượng' in row_str):
            header_skipped = True
            continue

        product = None
        ingredient = None
        quantity_val = Decimal(0)
        unit_val = ''

        if len(row) >= 10:
            prod_code = row[0].strip()
            prod_name = row[1].strip()
            ing_code = row[6].strip()
            ing_name = row[7].strip()
            qty_raw = row[8].strip().replace(',', '.')
            unit_val = row[9].strip()

            product = Product.objects.filter(code=prod_code).first() or Product.objects.filter(name__iexact=prod_name).first()
            ingredient = Ingredient.objects.filter(code=ing_code).first() or Ingredient.objects.filter(name__iexact=ing_name).first()
            try:
                quantity_val = Decimal(qty_raw or 0)
            except Exception:
                quantity_val = Decimal(0)

        elif len(row) >= 3:
            prod_key = row[0].strip()
            ing_key = row[1].strip()
            qty_raw = row[2].strip().replace(',', '.')
            unit_val = row[3].strip() if len(row) > 3 else ''

            product = Product.objects.filter(Q(code=prod_key) | Q(name__iexact=prod_key)).first()
            ingredient = Ingredient.objects.filter(Q(code=ing_key) | Q(name__iexact=ing_key)).first()
            try:
                quantity_val = Decimal(qty_raw or 0)
            except Exception:
                quantity_val = Decimal(0)

        if product and ingredient and quantity_val > 0:
            recipe, _ = Recipe.objects.get_or_create(
                product=product,
                defaults={'is_active': True, 'description': f'Công thức cho {product.name}'}
            )
            recipe.is_active = True
            recipe.save()

            if not unit_val:
                unit_val = ingredient.unit

            RecipeItem.objects.update_or_create(
                recipe=recipe,
                ingredient=ingredient,
                defaults={'quantity': quantity_val, 'unit': unit_val}
            )
            affected_products.add(product)
            imported_count += 1

    for p in affected_products:
        update_product_cost_from_recipe(p)

    return JsonResponse({
        'success': True,
        'imported_count': imported_count,
        'affected_dishes_count': len(affected_products),
        'message': f'Đã nhập thành công {imported_count} định lượng cho {len(affected_products)} món ăn.'
    })


@login_required
@inventory_permission_required
def warehouse_manage(request):
    # Hàm này dùng để: Trang Quản lý Kho hàng: Nhập Kho Tổng & Xuất Tách Thùng / Vỉ ra Đồ Hộp / Quả / Phần chờ bán trong ngày. (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    _ensure_sample_ingredients_exist()
    groups = list(Ingredient.objects.filter(is_active=True).values_list('group', flat=True).distinct().order_by('group'))
    groups = [g for g in groups if g]
    return render(request, 'inventory/pages/warehouse_manage.html', {
        'groups': groups,
        'total_ingredients': Ingredient.objects.filter(is_active=True).count(),
    })


@login_required
@inventory_permission_required
def warehouse_manage_action_api(request):
    # Hàm này dùng để: API xử lý nhanh cho chức năng Quản lý Kho hàng: - unpack: Xuất tách từ Thùng/Vỉ/Hộp trong kho tổng ra Đồ hộp / Quả / Phần đang chờ bán - quick_receipt: Nhập nhanh số lượng hàng vào kho tổng - return_to_warehouse: Hoàn trả lượng chờ bán (prep_stock) về lại kho tổng (current_stock) - update_pack_rule: Cập nhật quy cách đóng gói (1 Thùng/Vỉ = X Hộp/Quả) - reset_all_zero: Đưa toàn bộ số lượng nhập hàng, tồn kho và chờ bán về 0 (Input: request; Output: kết quả xử lý hoặc HttpResponse/JsonResponse tương ứng).
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Chỉ hỗ trợ phương thức POST.'}, status=405)

    try:
        body = json.loads(request.body.decode('utf-8'))
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Dữ liệu JSON không hợp lệ.'}, status=400)

    action = (body.get('action') or '').strip()

    try:
        if action == 'unpack':
            items = body.get('items', [])
            note = body.get('note', 'Xuất tách thùng/vỉ ra đồ hộp/suất chờ bán trong ngày')
            if not items:
                return JsonResponse({'ok': False, 'error': 'Vui lòng nhập số lượng cần xuất tách.'}, status=400)

            issue = create_and_confirm_issue(
                user=request.user,
                issue_type=StockIssue.IssueType.INTERNAL,
                receiver='Quầy / Bếp (Chờ bán trong ngày)',
                note=note,
                items_data=items,
                request=request,
            )
            return JsonResponse({
                'ok': True,
                'message': f'Đã xuất tách thành công (Phiếu {issue.issue_code}) sang trạng thái Đang chờ bán!',
            })

        elif action == 'quick_receipt':
            items = body.get('items', [])
            supplier = body.get('supplier', 'Nhập kho trực tiếp')
            note = body.get('note', 'Tự nhập hàng vào kho tổng')
            if not items:
                return JsonResponse({'ok': False, 'error': 'Vui lòng nhập số lượng nhập kho > 0.'}, status=400)

            receipt = create_and_confirm_receipt(
                user=request.user,
                supplier=supplier,
                note=note,
                items_data=items,
                request=request,
            )
            return JsonResponse({
                'ok': True,
                'message': f'Đã nhập kho thành công (Phiếu {receipt.receipt_code})!',
            })

        elif action == 'return_to_warehouse':
            ing_id = body.get('ingredient_id')
            with transaction.atomic():
                ing = Ingredient.objects.select_for_update().get(pk=ing_id)
                prep = ing.prep_stock or Decimal('0')
                if prep <= 0:
                    return JsonResponse({'ok': False, 'error': 'Mặt hàng này hiện không có lượng chờ bán nào để hoàn về kho.'}, status=400)
                pack_size = ing.pack_size if ing.pack_size and ing.pack_size > 0 else Decimal('1')
                return_stock_qty = prep / pack_size
                ing.current_stock = (ing.current_stock or Decimal('0')) + return_stock_qty
                ing.prep_stock = Decimal('0')
                ing.save(update_fields=('current_stock', 'prep_stock', 'updated_at'))
                StockTransaction.objects.create(
                    ingredient=ing,
                    transaction_type=StockTransaction.TransactionType.INCREASE,
                    quantity=return_stock_qty,
                    unit_cost=ing.average_cost,
                    balance_after=ing.current_stock,
                    prep_balance_after=Decimal('0'),
                    reference_type='return_prep',
                    note=f'Hoàn trả {prep:g} {ing.unpacked_unit} chờ bán về kho tổng (+{return_stock_qty:.2f} {ing.unit})',
                    created_by=request.user,
                )
            return JsonResponse({
                'ok': True,
                'message': f'Đã hoàn trả {prep:g} {ing.unpacked_unit} của "{ing.name}" về lại kho tổng!',
            })

        elif action == 'update_pack_rule':
            ing_id = body.get('ingredient_id')
            unit = (body.get('unit') or '').strip()
            pack_size = Decimal(str(body.get('pack_size', 1)).replace(',', '.'))
            unpacked_unit = (body.get('unpacked_unit') or '').strip()
            if pack_size <= 0:
                return JsonResponse({'ok': False, 'error': 'Quy cách đóng gói phải lớn hơn 0.'}, status=400)
            ing = get_object_or_404(Ingredient, pk=ing_id)
            if unit:
                ing.unit = unit
            ing.pack_size = pack_size
            if unpacked_unit:
                ing.unpacked_unit = unpacked_unit
            ing.save(update_fields=('unit', 'pack_size', 'unpacked_unit', 'updated_at'))
            return JsonResponse({
                'ok': True,
                'message': f'Đã cập nhật quy cách "{ing.name}": 1 {ing.unit} = {ing.pack_size:g} {ing.unpacked_unit}!',
            })

        elif action == 'reset_all_zero':
            with transaction.atomic():
                StockTransaction.objects.all().delete()
                StockReceiptItem.objects.all().delete()
                StockReceipt.objects.all().delete()
                StockIssueItem.objects.all().delete()
                StockIssue.objects.all().delete()
                StockAdjustmentItem.objects.all().delete()
                StockAdjustment.objects.all().delete()
                Ingredient.objects.all().update(current_stock=Decimal('0'), prep_stock=Decimal('0'))
            return JsonResponse({
                'ok': True,
                'message': 'Đã đưa toàn bộ số lượng nhập hàng, tồn kho và suất chờ bán về 0!',
            })

        return JsonResponse({'ok': False, 'error': 'Hành động không hợp lệ.'}, status=400)

    except ValidationError as e:
        msg = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
        return JsonResponse({'ok': False, 'error': msg}, status=400)
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)


@login_required
@require_GET
def products_availability_api(request):
    """API trả về số phần còn lại, tồn nguyên liệu gốc và công thức để đồng bộ thời gian thực trên Menu POS."""
    from .services import get_pos_stock_sync_payload
    payload = get_pos_stock_sync_payload()
    return JsonResponse({
        'ok': True,
        **payload,
    })
