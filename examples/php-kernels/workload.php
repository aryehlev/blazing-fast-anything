<?php
// Representative workload: used for profiling, real-input capture and
// application-level replay (its stdout must be identical with native kernels).

require __DIR__ . '/kernels.php';

// a fixed linear congruential generator, so every run sees the same data
$state = 1234;

function rnd(): float
{
    global $state;
    $state = ($state * 1103515245 + 12345) & 0x7fffffff;
    return $state / 2147483648;
}

function irand(int $lo, int $hi): int
{
    return $lo + (int)floor(rnd() * ($hi - $lo + 1));
}

$total = 0;
for ($round = 0; $round < 200; $round++) {
    $prices = [];
    for ($i = 0; $i < 2048; $i++) {
        $prices[] = round(rnd() * 5.0, 4);
    }
    $floor = round(0.5 + rnd() * 2.0, 2);
    $total += count_eligible_bids($prices, $floor);
    $feats = [];
    $weights = [];
    for ($i = 0; $i < 256; $i++) {
        $feats[] = rnd() * 2.0 - 1.0;
        $weights[] = rnd() * 2.0 - 1.0;
    }
    $total += (int)floor(dot($feats, $weights) * 1000);
    $ints = [];
    for ($i = 0; $i < 256; $i++) {
        $ints[] = irand(-1000, 1000);
    }
    $total += Stats::sum_squares($ints);
    $key = sprintf('user-%d|slot-%d', irand(0, 999999), irand(0, 99));
    $total ^= fnv1a32($key);
    scale_in_place($prices, 1.05);
    $total += close_pairs(array_slice($prices, 0, 600), 0.001);
    $total += collatz_steps(irand(1, 50000));
    $total += (int)floor(rms($weights) * 1e6);
}
printf("checksum %d\n", $total);
