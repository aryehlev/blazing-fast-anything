<?php
// The project's own tests: plain assertions, "ok" when they all hold.

require __DIR__ . '/../kernels.php';

$failed = 0;
function check(string $what, $got, $want): void
{
    global $failed;
    if ($got !== $want) {
        $failed++;
        fwrite(STDERR, "FAIL $what: got " . var_export($got, true) . ', want ' . var_export($want, true) . "\n");
    }
}

check('count_eligible_bids', count_eligible_bids([1.0, 2.5, 3.0, 0.5], 2.0), 2);
check('count_eligible_bids empty', count_eligible_bids([], 1.0), 0);
check('dot', dot([1.0, 2.0, 3.0], [4.0, 5.0, 6.0]), 32.0);
check('dot empty', dot([], []), 0.0);
check('fnv1a32 empty', fnv1a32(''), 2166136261);
check('fnv1a32 a', fnv1a32('a'), 0xe40c292c);
$xs = [1.0, -2.0, 0.5];
$copy = $xs;
scale_in_place($xs, 2.0);
check('scale_in_place', $xs, [2.0, -4.0, 1.0]);
check('scale_in_place copy', $copy, [1.0, -2.0, 0.5]);
check('close_pairs', close_pairs([0.0, 0.0005, 1.0, 1.0004], 0.001), 2);
check('collatz_steps 1', collatz_steps(1), 0);
check('collatz_steps 27', collatz_steps(27), 111);
check('rms', rms([3.0, 4.0]), sqrt(12.5));
check('sum_squares', Stats::sum_squares([1, -2, 3]), 14);
try {
    Stats::sum_squares([PHP_INT_MAX]);
    check('sum_squares overflow', 'no error', 'TypeError');
} catch (TypeError $e) {
    // the int overflowed into a float, which the declared result type rejects
}
check('int elements', dot([1, 2], [3, 4]), 11.0);
if ($failed) {
    exit(1);
}
echo "ok\n";
