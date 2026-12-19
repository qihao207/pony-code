import sys
sys.path.insert(0, '.')
from buggy_calculator import *

# === Bug 1: process_data(None) 不应该崩溃 ===
try:
    result = process_data(None)
    assert result == [], f"Expected [], got {result}"
    print("Bug 1 FIXED: process_data(None) returns []")
except Exception as e:
    print(f"Bug 1 NOT FIXED: process_data(None) crashed: {type(e).__name__}: {e}")

# === Bug 2: calculate_average(None) 不应该崩溃 ===
try:
    result = calculate_average(None)
    print(f"Bug 2 NOT FIXED: calculate_average(None) returned {result}")
except ValueError as e:
    if "Cannot calculate average of None" in str(e):
        print("Bug 2 FIXED: calculate_average(None) raises ValueError with clear message")
    else:
        print(f"Bug 2 PARTIAL: {e}")
except Exception as e:
    print(f"Bug 2 NOT FIXED: calculate_average(None) crashed: {type(e).__name__}: {e}")

# === 功能完整性验证 ===
assert add(3, 2) == 5
assert subtract(3, 2) == 1
assert multiply(3, 2) == 6
assert divide(10, 2) == 5.0

try:
    divide(1, 0)
    assert False
except ValueError:
    pass

try:
    calculate('mod', 1, 2)
    assert False
except ValueError:
    pass

assert calculate_average([1, 2, 3]) == 2.0
try:
    calculate_average([])
    assert False
except ValueError:
    pass

assert safe_divide(1, 0) is None
assert safe_divide(6, 3) == 2.0

assert process_data(['A', None, 'B']) == ['A', 'B']
assert process_data(None) == []

assert User('A', 18).is_adult() == True
assert User('B', 17).is_adult() == False

users = [User('Alice', 25), User('Bob', 17)]
assert format_user_summary(users) == ['Alice is 25 years old', 'Bob is 17 years old']

print("=== ALL TESTS PASSED ===")
