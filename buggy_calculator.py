def add(a, b):
    return a + b


def subtract(a, b):
    
    return a - b


def multiply(a, b):
    return a * b


def divide(a, b):
    if b == 0:
        raise ValueError("Cannot divide by zero")
    return a / b


def calculate(operation, a, b):
    if operation == "add":
        result = add(a, b)
    elif operation == "subtract":
        result = subtract(a, b)
    elif operation == "multiply":
        result = multiply(a, b)
    elif operation == "divide":
        result = divide(a, b)
    else:
        raise ValueError(f"Unknown operation: {operation}")

    print(f"Result: {result}")
    return result


def get_user_input():
    op = input("Enter operation (add/subtract/multiply/divide) or 'quit': ")
    if op == "quit":
        return op, None, None
    a = float(input("Enter first number: "))
    b = float(input("Enter second number: "))
    return op, a, b


def main():
    print("Simple Calculator")
    print("=================")

    while True:
        op, a, b = get_user_input()

        if op == "quit":
            print("Goodbye!")
            break

        try:
            calculate(op, a, b)
        except (ValueError, ZeroDivisionError) as e:
            print(f"Error: {e}")


def calculate_average(numbers):
    total = sum(numbers)
    count = len(numbers)
    if count == 0:
        raise ValueError("Cannot calculate average of empty list")
    return total / count


def safe_divide(a, b):
    if b == 0:
        return None
    return a / b


def process_data(items):
    result = []
    for i in range(len(items)):
        item = items[i]
        if item is not None:
            try:
                result.append(item.upper())
            except AttributeError:
                result.append(item)
    return result


class User:
    def __init__(self, name, age):
        self.name = name
        self.age = age

    def is_adult(self):
        return self.age >= 18


def create_users():
    users_data = [
        {"name": "Alice", "age": 25},
        {"name": "Bob", "age": 17},
        {"name": "Charlie", "age": 30},
    ]

    users = []
    for data in users_data:
        user = User(data["name"], data["age"])
        users.append(user)

    return users


def filter_adults(users):
    adults = []
    for user in users:
        if user.is_adult():
            adults.append(user)
    return adults


def format_user_summary(users):
    summaries = []
    for user in users:
        summary = f"{user.name} is {user.age} years old"
        summaries.append(summary)
    return summaries


if __name__ == "__main__":
    main()
