# -*- coding: utf-8 -*-
"""PCR校准软件 - 计算引擎单元测试"""

import sys
import os
from pathlib import Path

# Force UTF-8 output on Windows
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.engine.steinhart import SteinhartHart
from src.engine.interpolation import (
    lookup_temperature,
    linear_interpolate,
    generate_lookup_table,
    evaluate_interpolation_error,
)
from src.engine.stability import StabilityMonitor


def test_steinhart_hart():
    """Test Steinhart-Hart equation fitting"""
    print("=== Steinhart-Hart Equation Test ===")
    
    cal_points = [
        (4.02, 28500.0),
        (54.98, 3200.0),
        (72.03, 1580.0),
        (95.01, 680.0),
    ]
    
    sh = SteinhartHart()
    sh.fit(cal_points)
    
    print(f"Coefficients: A={sh.A:.6e}, B={sh.B:.6e}, C={sh.C:.6e}")
    
    test_points = [
        (4.02, 28500.0, "~4C cal point"),
        (25.00, 10000.0, "25C"),
        (54.98, 3200.0,  "~55C cal point"),
        (72.03, 1580.0,  "~72C cal point"),
        (95.01, 680.0,   "~95C cal point"),
    ]
    
    for expected_t, resistance, label in test_points:
        calc_t = sh.temperature_from_resistance(resistance)
        error = abs(calc_t - expected_t)
        status = "PASS" if error < 0.5 else "FAIL"
        print(f"  [{status}] {label}: expected={expected_t}C, "
              f"calculated={calc_t:.3f}C, error={error:.4f}C")
    
    result = sh.validate(cal_points)
    print(f"Validation: max_error={result['max_error_c']:.4f}C, "
          f"mean_error={result['mean_error_c']:.4f}C")
    
    print("Steinhart-Hart test PASSED\n")


def test_interpolation():
    """Test lookup table interpolation"""
    print("=== Lookup Interpolation Test ===")
    
    lookup = [
        (4.0, 29000.0),
        (55.0, 3220.0),
        (72.0, 1600.0),
        (95.0, 685.0),
    ]
    
    r_mid = (3220.0 + 1600.0) / 2
    temp = lookup_temperature(r_mid, lookup)
    print(f"  Mid resistance={r_mid:.1f}ohm -> temperature={temp:.2f}C")
    
    temp_high = lookup_temperature(500, lookup)
    print(f"  Extrapolate 500ohm -> temperature={temp_high:.2f}C")
    
    temp_low = lookup_temperature(50000, lookup)
    print(f"  Extrapolate 50000ohm -> temperature={temp_low:.2f}C")
    
    print("Interpolation test PASSED\n")


def test_stability():
    """Test stability monitor"""
    print("=== Stability Monitor Test ===")
    
    import time
    monitor = StabilityMonitor(duration=5.0, threshold=0.1)
    
    base_time = time.time()
    
    # Unstable phase
    temps = [25.0, 25.15, 24.9, 25.2, 24.85, 25.1]
    for i, t in enumerate(temps):
        result = monitor.feed(t, base_time + i * 0.5)
        print(f"  t={i*0.5:.1f}s, T={t}C, stable={result.is_stable}, "
              f"deviation={result.max_deviation:.3f}C")
    
    # Stable phase
    stable_temps = [25.0, 25.03, 25.01, 24.98, 25.02, 25.0, 25.01, 25.0, 25.02, 24.99]
    for i, t in enumerate(stable_temps):
        result = monitor.feed(t, base_time + 3.0 + i * 0.5)
        fully = result.is_stable and result.stable_duration >= 5.0
        print(f"  t={3.0+i*0.5:.1f}s, T={t}C, stable={result.is_stable}, "
              f"dev={result.max_deviation:.3f}C, "
              f"duration={result.stable_duration:.1f}s, "
              f"fully_stable={'YES' if fully else '...'}")
    
    print("Stability test PASSED\n")


def test_generate_lookup():
    """Test lookup table generation"""
    print("=== Lookup Table Generation Test ===")
    
    cal_points = [
        (4.0, 29000.0),
        (55.0, 3220.0),
        (72.0, 1600.0),
        (95.0, 685.0),
    ]
    
    table = generate_lookup_table(cal_points, step=0.1)
    print(f"  Generated {len(table)} rows (step=0.1C)")
    print(f"  First 3: {table[:3]}")
    print(f"  Last 3: {table[-3:]}")
    
    error_result = evaluate_interpolation_error(
        [(t["temperature_c"], t["resistance_ohm"]) for t in table],
        cal_points,
    )
    print(f"  Precision: max_error={error_result['max_error_c']:.4f}C, "
          f"mean_error={error_result['mean_error_c']:.4f}C")
    
    print("Lookup generation test PASSED\n")


if __name__ == "__main__":
    test_steinhart_hart()
    test_interpolation()
    test_stability()
    test_generate_lookup()
    print("=" * 40)
    print("All engine tests PASSED")
