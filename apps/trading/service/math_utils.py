"""Utility thuần toán học phục vụ làm tròn giá và rải lệnh chứng khoán.

Không phụ thuộc vào Django models hay database để có thể import và test độc lập.
"""
import math


def round_to_unit(value: float, unit: float) -> float:
    """Làm tròn giá trị theo bước đơn vị unit."""
    if unit == 0:
        return value
    return round(round(value / unit) * unit, 2)


def round_up_to_unit(val1: float, val2: float, unit: float) -> float:
    """Làm tròn lên giá trung bình theo bước đơn vị unit."""
    average = (val1 + val2) / 2
    if unit == 0:
        return average
    return math.ceil(average / unit) * unit


def calculate_ladder_prices(base_start_price: float, add_price: float, step_price: float,
                            count: int, side: str = "B", min_price: float = 0.0,
                            max_price: float = 1e9, existing_prices: set = None) -> list:
    """Tính danh sách các mức giá rải lệnh đảm bảo các mức giá phân biệt, không bao giờ trùng lặp.

    side='B': Mua -> base = round_to_unit(base_start_price - add_price, step_price), lùi dần
    side='S': Bán -> base = round_to_unit(base_start_price + add_price, step_price), tiến dần
    """
    if step_price <= 0:
        step_price = 0.1

    used = set(existing_prices or [])
    prices = []

    if str(side).upper() == "B":
        base_price = round_to_unit(base_start_price - add_price, step_price)
        for i in range(count):
            p = round_to_unit(base_price - i * step_price, step_price)
            # Nếu p đã nằm trong used, lùi tiếp 1 bước giá cho đến khi không trùng
            while p in used and p > min_price:
                p = round_to_unit(p - step_price, step_price)
            if min_price > 0 and p < min_price:
                p = round(min_price, 2)
            used.add(p)
            prices.append(p)
    else:
        base_price = round_to_unit(base_start_price + add_price, step_price)
        for i in range(count):
            p = round_to_unit(base_price + i * step_price, step_price)
            # Nếu p đã nằm trong used, tăng tiếp 1 bước giá cho đến khi không trùng
            while p in used and p < max_price:
                p = round_to_unit(p + step_price, step_price)
            if max_price < 1e9 and p > max_price:
                p = round(max_price, 2)
            used.add(p)
            prices.append(p)

    return prices
