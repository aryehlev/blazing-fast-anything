<?php
// See shapes.js. PHP makes "1" and 1 the same key of an array, and == compares loosely.
declare(strict_types=1);

final class Row { public function __construct(public int|string|null $id) {} }

function ok_strict(array $values): array {
    $seen = [];
    foreach ($values as $v) {
        if (!in_array($v, $seen, true)) $seen[] = $v;
    }
    return $seen;
}

function ok_int(array $values): array {
    $seen = array();
    foreach ($values as $x) {
        $n = (int) $x;
        if (in_array($n, $seen, true)) {
            continue;
        }
        $seen[] = $n;
    }
    return $seen;
}

function ok_loose(array $values): array {
    $seen = [];
    foreach ($values as $v) {
        if (!in_array($v, $seen)) {
            $seen[] = $v;
        }
    }
    return $seen;
}

function ok_search(array $values): array {
    $seen = []; $twice = 0;
    foreach ($values as $v) {
        if (array_search($v, $seen, true) !== false) { $twice++; continue; }
        array_push($seen, $v);
    }
    return [$seen, $twice, count($seen)];
}

function ok_flag(array $values): array {
    $seen = [];
    foreach ($values as $v) {
        $found = false;
        foreach ($seen as $s) {
            if ($s === $v) {
                $found = true;
                break;
            }
        }
        if (!$found) {
            $seen[] = $v;
        }
    }
    return $seen;
}

function ok_continue(array $values): array {
    $seen = [];
    foreach ($values as $v) {
        for ($i = 0; $i < count($seen); $i++) {
            if ($seen[$i] === $v) continue 2;
        }
        $seen[] = $v;
    }
    return $seen;
}

function ok_property(array $rows): array {
    $ids = [];
    foreach ($rows as $row) {
        if (!in_array($row->id, $ids, true)) {
            $ids[] = $row->id;
        }
    }
    return $ids;
}

function ok_computed(array $values): array {
    $seen = [];
    $out = [];
    foreach ($values as $v) {
        if (!in_array(gettype($v), $seen, true)) {
            $seen[] = gettype($v);
            $out[] = $v;
        }
    }
    return $out;
}

function ok_literal(array $values): array {
    $seen = [];
    foreach ($values as $v) {
        if ($v === null && !in_array('none', $seen, true)) $seen[] = 'none';
        elseif (!in_array($v, $seen, true)) $seen[] = $v;
    }
    return $seen;
}

function no_pop(array $values): array {
    $seen = [];
    foreach ($values as $v) {
        if (!in_array($v, $seen, true)) $seen[] = $v;
        if (count($seen) > 3) array_shift($seen);
    }
    return $seen;
}

function no_reference(array $values): array {
    $seen = [];
    $other = &$seen;
    foreach ($values as $v) {
        if (!in_array($v, $seen, true)) $seen[] = $v;
        if (count($other) > 3) $other = [];
    }
    return $seen;
}

function no_unset(array $values): array {
    $seen = [];
    foreach ($values as $k => $v) {
        if (!in_array($v, $seen, true)) $seen[] = $v;
        if ($k === 4) unset($seen[0]);
    }
    return $seen;
}

function no_closure(array $values): array {
    $seen = [];
    $drop = function () use (&$seen) { $seen = []; };
    foreach ($values as $v) {
        if (!in_array($v, $seen, true)) $seen[] = $v;
        if ($v === null) $drop();
    }
    return $seen;
}

function no_dynamic(array $values): array {
    $seen = [];
    $name = 'seen';
    foreach ($values as $v) {
        if (!in_array($v, $seen, true)) $seen[] = $v;
        if ($v === null) $$name = [];
    }
    return $seen;
}

function no_static(array $values): array {
    static $seen = [];
    foreach ($values as $v) if (!in_array($v, $seen, true)) $seen[] = $v;
    return $seen;
}

function no_once(array $values): bool {
    $seen = [];
    $seen[] = $values[0] ?? 1;
    return in_array(1, $seen, true);
}

$o = new stdClass;
$values = [1, "1", 1.0, NAN, 2, NAN, -0.0, 0, "s1", "", null, $o, $o, "a", "A", "a", 1.5, 1.5, true, 1, "01", null, [1], [1], "b", false, PHP_INT_MAX, "9223372036854775807"];
foreach (['ok_strict', 'ok_loose', 'ok_search', 'ok_flag', 'ok_continue', 'ok_computed', 'ok_literal', 'no_pop', 'no_reference', 'no_unset', 'no_closure',
          'no_dynamic', 'no_static', 'no_once'] as $f) {
    echo $f === '' ? '' : substr($f, 3), "\n";
    var_dump($f($values), $f([]), $f([3, 1, 2, 3, 1]), $f(["b", "a", "b"]));
}
var_dump(ok_int([1, "1", 2.5, 2, true]), ok_property([new Row(1), new Row("1"), new Row(1), new Row(null), new Row(null)]));
