<?php

declare(strict_types=1);

// The hot paths of examples/python-kernels, in PHP 8. Types come from the
// declarations; what an array holds comes from the docblock.

/**
 * How many bids clear the floor price.
 *
 * @param float[] $prices
 */
function count_eligible_bids(array $prices, float $floor): int
{
    $n = 0;
    foreach ($prices as $p) {
        if ($p >= $floor) {
            $n++;
        }
    }
    return $n;
}

/**
 * @param float[] $a
 * @param float[] $b
 */
function dot(array $a, array $b): float
{
    $s = 0.0;
    for ($i = 0; $i < count($a); $i++) {
        $s += $a[$i] * $b[$i];
    }
    return $s;
}

/** FNV-1a, 32-bit, over the bytes of a string. */
function fnv1a32(string $s): int
{
    $h = 2166136261;
    $n = strlen($s);
    for ($i = 0; $i < $n; $i++) {
        $h = (($h ^ ord($s[$i])) * 16777619) & 0xffffffff;
    }
    return $h;
}

/**
 * Multiply every price by $k, in place.
 *
 * @param float[] $xs
 */
function scale_in_place(array &$xs, float $k): void
{
    for ($i = 0; $i < count($xs); $i++) {
        $xs[$i] = $xs[$i] * $k;
    }
}

/**
 * Pairs of values closer than $eps.
 *
 * @param float[] $xs
 */
function close_pairs(array $xs, float $eps): int
{
    $n = count($xs);
    $c = 0;
    for ($i = 0; $i < $n; $i++) {
        for ($j = $i + 1; $j < $n; $j++) {
            if (abs($xs[$i] - $xs[$j]) < $eps) {
                $c++;
            }
        }
    }
    return $c;
}

/** Steps of the Collatz sequence from $n down to 1 (it never ends for $n <= 0). */
function collatz_steps(int $n): int
{
    $x = $n;
    $steps = 0;
    while ($x != 1) {
        if ($x % 2 == 0) {
            $x = intdiv($x, 2);
        } else {
            $x = 3 * $x + 1;
        }
        $steps++;
    }
    return $steps;
}

/**
 * Root mean square. $s starts as the int 0 and becomes a float.
 *
 * @param float[] $xs
 */
function rms(array $xs): float
{
    $s = 0;
    foreach ($xs as $x) {
        $s += $x * $x;
    }
    return sqrt($s / (float)count($xs));
}

final class Stats
{
    /**
     * @param int[] $xs
     */
    public static function sum_squares(array $xs): int
    {
        $s = 0;
        foreach ($xs as $x) {
            $s += $x * $x;
        }
        return $s;
    }
}
