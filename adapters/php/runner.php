<?php
// BFA runner for PHP: runs the project's code for BFA's PHP adapter
// (bfa_adapter.py). The protocol is in adapters/common/bfa_host.py: JSON
// lines on the file descriptors named by BFA_RUNNER_FDS; whatever user code
// prints goes to the adapter's stderr. The adapter enforces timeouts by
// killing this process, so nothing here interrupts user code.
//
// Native candidates are loaded the way a port loads them (bfa_native.php):
// FFI calls the library's exported `<ext>_register`, which registers the
// glue's internal functions with the running engine; nothing here uses dl().
// Profiling and argument capture do not run here: the adapter runs the
// workload in a child `php` with instrument.php prepended.

final class BfaRunner
{
    const EXACT = 9007199254740992; // 2 ** 53

    /** @var resource */
    private static $out;
    private static string $root = '';
    private static array $corpora = [];
    private static array $cases = [];
    private static array $natives = [];
    private static array $keep = [];
    private static array $variants = [];

    // ------------------------------------------------------------ values
    public static function dec($j)
    {
        if ($j === null || is_bool($j) || is_int($j) || is_string($j)) {
            return $j;
        }
        if (is_float($j)) {
            return $j;
        }
        if (is_array($j) && array_is_list($j)) {
            $r = [];
            foreach ($j as $x) {
                $r[] = self::dec($x);
            }
            return $r;
        }
        if (is_array($j)) {
            if (array_key_exists('f', $j)) {
                return unpack('E', hex2bin($j['f']))[1];
            }
            if (array_key_exists('i', $j)) {
                $s = (string)$j['i'];
                $v = filter_var($s, FILTER_VALIDATE_INT);
                // past the int range, a PHP integer literal is a float: so is this value
                return $v === false ? (float)$s : $v;
            }
            if (array_key_exists('b', $j)) {
                return hex2bin($j['b']);
            }
            if (array_key_exists('t', $j)) {
                return array_map([self::class, 'dec'], $j['t']);
            }
            if (array_key_exists('d', $j)) {
                $r = [];
                foreach ($j['d'] as [$k, $v]) {
                    $k = self::dec($k);
                    if (!is_int($k) && !is_string($k)) {
                        throw new InvalidArgumentException('array keys are ints or strings');
                    }
                    $r[$k] = self::dec($v);
                }
                return $r;
            }
        }
        throw new InvalidArgumentException('cannot decode ' . substr(json_encode($j), 0, 80));
    }

    public static function enc($v, int $depth = 0)
    {
        if ($depth > 64) {
            return ['r' => '...', 'ty' => get_debug_type($v)];
        }
        if ($v === null || is_bool($v)) {
            return $v;
        }
        if (is_int($v)) {
            return ($v <= self::EXACT && $v >= -self::EXACT) ? $v : ['i' => (string)$v];
        }
        if (is_float($v)) {
            return ['f' => bin2hex(pack('E', $v))];
        }
        if (is_string($v)) {
            return ['b' => bin2hex($v)];
        }
        if (is_array($v)) {
            if (array_is_list($v)) {
                $r = [];
                foreach ($v as $x) {
                    $r[] = self::enc($x, $depth + 1);
                }
                return $r;
            }
            $d = [];
            foreach ($v as $k => $x) {
                $d[] = [self::enc($k, $depth + 1), self::enc($x, $depth + 1)];
            }
            return ['d' => $d];
        }
        return ['r' => substr(self::safe(print_r($v, true)), 0, 200), 'ty' => get_debug_type($v)];
    }

    public static function safe(string $s): string
    {
        return mb_check_encoding($s, 'UTF-8') ? $s : bin2hex($s);
    }

    // --------------------------------------------------------- functions
    private static function loadFile(?string $file): void
    {
        if ($file === null || $file === '') {
            return;
        }
        $path = self::$root . '/' . $file;
        self::quietly(static function () use ($path) {
            require_once $path;
        });
    }

    private static function quietly(callable $f)
    {
        $level = error_reporting(E_ALL & ~E_DEPRECATED & ~E_NOTICE & ~E_WARNING);
        try {
            return $f();
        } finally {
            error_reporting($level);
        }
    }

    /** The function as the checkout defines it (ports included). */
    private static function current(array $t): callable
    {
        self::loadFile($t['file'] ?? null);
        if ($t['kind'] === 'function') {
            if (!function_exists($t['name'])) {
                throw new RuntimeException("function {$t['name']} is not defined after loading {$t['file']}");
            }
            return $t['name'];
        }
        $m = new ReflectionMethod($t['class'], $t['method']);
        if (!$m->isStatic()) {
            throw new RuntimeException("{$t['class']}::{$t['method']} is not static");
        }
        return $m->getClosure(null);
    }

    /** The glue's functions for a candidate library, registered once. */
    private static function native(string $lib, string $ext): array
    {
        if (isset(self::$natives[$lib])) {
            return self::$natives[$lib];
        }
        if (!function_exists($ext)) {
            if (!extension_loaded('ffi')) {
                throw new RuntimeException('the FFI extension is needed to load native candidates');
            }
            $ffi = FFI::cdef("int {$ext}_register(const char *path, long version);", $lib);
            $rc = $ffi->{$ext . '_register'}($lib, PHP_VERSION_ID);
            self::$keep[] = $ffi;
            if ($rc !== 0) {
                throw new RuntimeException("the glue of $lib refused to register its functions (code $rc)");
            }
        }
        $why = self::probe($ext);
        if ($why !== null) {
            throw new RuntimeException("the glue's layout probe failed: $why");
        }
        return self::$natives[$lib] = [$ext, $ext . '_stats'];
    }

    /** The same self-test bfa_native.php runs before it enables a kernel. */
    public static function probe(string $ext): ?string
    {
        $fn = $ext . '_probe';
        if (!function_exists($fn)) {
            return "$fn is missing";
        }
        $ys = [0.5, 7];
        $copy = $ys;
        $r = $fn(1.5, 7, true, 'ab', [2.5, -3], $ys);
        if (!is_int($r) || ($r & 0xff) !== 42) {
            return 'probe check ' . var_export($r, true) . ' failed';
        }
        if ($ys !== [4.25, 7] || $copy !== [0.5, 7]) {
            return 'writing through a reference did not separate the array';
        }
        $rf = new ReflectionFunction($fn);
        $ps = $rf->getParameters();
        if (count($ps) !== 6 || !$ps[5]->isPassedByReference() || $ps[0]->isPassedByReference()) {
            return 'argument info is not what the glue declared';
        }
        return null;
    }

    private static function stats(?string $statsFn): array
    {
        return $statsFn === null ? [0, 0] : $statsFn();
    }

    /**
     * Call $fn with the case's arguments; errors (warnings included) become
     * the outcome's error.
     */
    private static function runOne(callable $fn, array &$args): array
    {
        $rec = ['ret' => null, 'mut' => [], 'error' => null, 'fallback' => false];
        set_error_handler(static function (int $no, string $msg) {
            if (error_reporting() & $no) {
                throw new ErrorException($msg, 0, $no);
            }
            return true;
        });
        try {
            $rec['ret'] = self::enc($fn(...$args));
        } catch (Throwable $e) {
            $rec['error'] = get_class($e);
        } finally {
            restore_error_handler();
        }
        return $rec;
    }

    /** [callable, stats fn or null, is native] for execute/bench. */
    private static function impl(array $p): array
    {
        $ref = self::current($p['target']);
        $imp = $p['impl'];
        if ($imp['kind'] === 'reference') {
            return [$ref, null];
        }
        if ($imp['kind'] !== 'native') {
            throw new InvalidArgumentException("unknown implementation {$imp['kind']}");
        }
        [$nat, $stats] = self::native($imp['lib'], $imp['ext']);
        $void = ($p['target']['returns'] ?? '') === 'void';
        // what the hook in a ported function does
        $call = static function (&...$args) use ($nat, $ref, $void) {
            $r = $nat(...$args);
            if ($r !== null) {
                return $void ? null : $r;
            }
            return $ref(...$args);
        };
        return [$call, $stats];
    }

    // ------------------------------------------------------------ methods
    public static function m_hello(array $p): array
    {
        ob_start();
        phpinfo(INFO_GENERAL);
        $info = ob_get_clean();
        preg_match('/^PHP Extension => (\d+)$/m', $info, $api);
        preg_match('/^PHP Extension Build => (\S+)$/m', $info, $build);
        return [
            'runtime' => 'php',
            'version' => PHP_VERSION,
            'version_id' => PHP_VERSION_ID,
            'api' => isset($api[1]) ? (int)$api[1] : null,
            'build' => $build[1] ?? null,
            'zts' => PHP_ZTS,
            'debug' => PHP_DEBUG,
            'int_size' => PHP_INT_SIZE,
            'ffi' => extension_loaded('ffi'),
            'os' => PHP_OS_FAMILY,
            'machine' => php_uname('m'),
        ];
    }

    /** Tokens of a file or text (as text or hex): [name, byte offset, byte length, line], no whitespace. */
    public static function m_tokens(array $p): array
    {
        $src = array_key_exists('text', $p) ? $p['text']
            : (array_key_exists('hex', $p) ? hex2bin($p['hex']) : file_get_contents(self::$root . '/' . $p['file']));
        if ($src === false) {
            throw new RuntimeException("cannot read {$p['file']}");
        }
        $out = [];
        foreach (PhpToken::tokenize($src) as $t) {
            if ($t->id === T_WHITESPACE) {
                continue;
            }
            $out[] = [$t->id < 256 ? $t->text : $t->getTokenName(), $t->pos, strlen($t->text), $t->line];
        }
        return ['tokens' => $out, 'size' => strlen($src)];
    }

    public static function m_load_corpus(array $p): array
    {
        $types = $p['types'];
        $mut = [];
        foreach ($types as $i => $t) {
            if (str_starts_with($t, 'mut_')) {
                $mut[] = $i;
            }
        }
        $cases = [];
        foreach ($p['cases'] as $c) {
            $cases[] = array_map([self::class, 'dec'], $c);
        }
        self::$corpora[$p['id']] = [$cases, $mut];
        return ['cases' => count($cases)];
    }

    public static function m_drop(array $p): array
    {
        unset(self::$corpora[$p['id']], self::$cases[$p['id']]);
        return [];
    }

    public static function m_execute(array $p, callable $item): array
    {
        [$fn, $stats] = self::impl($p);
        [$cases, $mut] = self::$corpora[$p['id']];
        $n = count($cases);
        for ($i = $p['start'] ?? 0; $i < $n; $i++) {
            $args = $cases[$i];
            $before = self::stats($stats)[1];
            $rec = self::runOne($fn, $args);
            foreach ($mut as $k) {
                $rec['mut'][] = self::enc($args[$k]);
            }
            if ($stats !== null) {
                $rec['fallback'] = self::stats($stats)[1] > $before;
            }
            $item($rec);
        }
        return [];
    }

    public static function m_bench(array $p): array
    {
        [$fn] = self::impl($p);
        [$cases, $mut] = self::$corpora[$p['id']];
        $inner = $p['inner'] ?? 1;
        gc_collect_cycles();
        gc_disable();
        // warnings would be timed too: the outcomes are compared by execute, not here
        set_error_handler(static fn() => true);
        $total = 0;
        try {
            if (!$mut) {
                $t0 = hrtime(true);
                for ($r = 0; $r < $inner; $r++) {
                    foreach ($cases as $a) {
                        try {
                            $fn(...$a);
                        } catch (Throwable $e) {
                        }
                    }
                }
                $total = hrtime(true) - $t0;
            } else {
                for ($r = 0; $r < $inner; $r++) {
                    foreach ($cases as $a) {
                        // arrays copy on write: both implementations pay for
                        // separating the caller's array inside the call
                        $args = $a;
                        $t0 = hrtime(true);
                        try {
                            $fn(...$args);
                        } catch (Throwable $e) {
                        }
                        $total += hrtime(true) - $t0;
                    }
                }
            }
        } finally {
            restore_error_handler();
            gc_enable();
        }
        return ['ns' => $total];
    }

    public static function m_load_cases(array $p): array
    {
        self::$cases[$p['id']] = $p['cases'];
        return ['cases' => count($p['cases'])];
    }

    public static function m_run_cases(array $p, callable $item): array
    {
        $t = $p['target'];
        $imp = $p['impl'] ?? ['kind' => 'current'];
        if ($imp['kind'] === 'current') {
            $fn = self::current($t);
        } elseif ($imp['kind'] === 'source') {
            $fn = self::variant($t, $imp);
        } else {
            throw new InvalidArgumentException("unknown replay implementation {$imp['kind']}");
        }
        $cases = self::$cases[$p['id']];
        $end = min($p['end'] ?? count($cases), count($cases));
        for ($i = $p['start'] ?? 0; $i < $end; $i++) {
            $args = array_map([self::class, 'dec'], $cases[$i]);
            $rec = self::runOne($fn, $args);
            foreach ($args as $a) {
                $rec['mut'][] = self::enc($a);
            }
            $item($rec);
        }
        $st = (array)self::m_native_status([])['kernels'];
        return ['native' => $st[$p['function']] ?? null];
    }

    /** A variant (a planted bug) defined next to the original under a fresh name. */
    private static function variant(array $t, array $imp): callable
    {
        self::loadFile($t['file'] ?? null);
        $key = $imp['code'];
        if (!isset(self::$variants[$key])) {
            self::quietly(static function () use ($key) {
                eval($key);
            });
            $call = $imp['call'];
            self::$variants[$key] = is_array($call)
                ? (new ReflectionMethod($call[0], $call[1]))->getClosure(null)
                : $call;
        }
        return self::$variants[$key];
    }

    public static function m_native_status(array $p): array
    {
        if (!is_file(self::$root . '/bfa_native/bfa_native.php')) {
            return ['present' => false, 'kernels' => (object)[]];
        }
        if (class_exists('BfaNative', false) && method_exists('BfaNative', 'status')) {
            return ['present' => true, 'imported' => true, 'kernels' => (object)BfaNative::status()];
        }
        return ['present' => true, 'imported' => false, 'kernels' => (object)[]];
    }

    // -------------------------------------------------------------- serve
    public static function serve(): void
    {
        $fds = explode(',', (string)getenv('BFA_RUNNER_FDS'));
        if (count($fds) !== 2) {
            fwrite(STDERR, "BFA_RUNNER_FDS is not set\n");
            exit(2);
        }
        $in = fopen('php://fd/' . (int)$fds[0], 'r');
        self::$out = fopen('php://fd/' . (int)$fds[1], 'w');
        self::$root = $GLOBALS['argv'][1] ?? getcwd();
        // user output (echo, print) goes to the adapter's stderr
        ob_start(static function (string $buf) {
            fwrite(STDERR, $buf);
            return '';
        }, 1);
        while (($line = fgets($in)) !== false) {
            if (trim($line) === '') {
                continue;
            }
            $req = json_decode($line, true, 512, JSON_BIGINT_AS_STRING);
            $rid = $req['id'] ?? null;
            $meth = 'm_' . ($req['method'] ?? '');
            try {
                if (!method_exists(self::class, $meth)) {
                    throw new BadMethodCallException("unknown method {$req['method']}");
                }
                $params = $req['params'] ?? [];
                $item = static function ($it) use ($rid) {
                    self::write(['id' => $rid, 'item' => $it]);
                };
                $result = in_array($meth, ['m_execute', 'm_run_cases'], true)
                    ? [self::class, $meth]($params, $item) : [self::class, $meth]($params);
                self::write(['id' => $rid, 'result' => (object)$result]);
            } catch (Throwable $e) {
                self::write(['id' => $rid, 'error' => self::safe(get_class($e) . ': ' . $e->getMessage())]);
            }
        }
    }

    private static function write(array $msg): void
    {
        $s = json_encode($msg, JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE | JSON_PRESERVE_ZERO_FRACTION);
        if ($s === false) {
            $s = json_encode(['id' => $msg['id'] ?? null, 'error' => 'cannot encode: ' . json_last_error_msg()]);
        }
        fwrite(self::$out, $s . "\n");
        fflush(self::$out);
    }
}

if (realpath($_SERVER['SCRIPT_FILENAME'] ?? '') === __FILE__) {
    BfaRunner::serve();
}
