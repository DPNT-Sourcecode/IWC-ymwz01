import pytest


class SumSolution:
    """Class to handle computation fo the sum of two numbers."""
    
    def compute(self, x: int, y: int) -> int:
        """Returns the sum of x and y."""
        return x + y


@pytest.mark.parametrize("x, y, expected", [
    (1, 2, 3),
    (-1, 1, 0),
    (0, 0, 0),
    (123456789, 987654321, 1111111110)
])
def test_sum_solution(x, y, expected):
    """Test cases for the SumSolution."""
    solution = SumSolution()
    assert solution.compute(x, y) == expected


