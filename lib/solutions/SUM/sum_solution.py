import pytest


class SumSolution:
    
    def compute(self, x, y):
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

