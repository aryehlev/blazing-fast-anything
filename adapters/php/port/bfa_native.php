<?php
// Native kernels for this project, generated and verified by BlazinglyFastAnything.
//
// Each kernel in kernels.json speeds up one PHP function. The kernel is the
// verified assembly in kernels/<symbol>/kernel.s; the boundary glue (glue.s,
// also assembly) is a PHP extension whose function checks argument types
// exactly, converts them, and returns NULL for any input the kernel does not
// handle. A block at the top of each ported function calls it and, on NULL,
// runs the PHP code below as before. Behaviour is unchanged; only speed
// differs.
//
//     php bfa_native/build.php      # assemble and link (clang, cc or gcc as driver)
//     BFA_DISABLE=1                 # run the original PHP everywhere
//
// Loading: install() registers each kernel's functions through FFI (the
// glue's exported <ext>_register, from inside this process; dl() is not
// used), which works in the CLI with PHP's default `ffi.enable=preload`.
// Where FFI is off (php-fpm by default), load each built library as an
// ordinary extension instead and install() finds it already there:
//
//     php -d extension=/abs/path/bfa_native/_build/<ext>.so script.php
//     extension=/abs/path/bfa_native/_build/<ext>.so      (php.ini)
//
// Either way a kernel is used only on the platform it was verified for, with
// every instruction-set extension its assembly may use, on the PHP minor
// version and build it was verified with (non-thread-safe, non-debug), and
// after a probe of the engine layouts the glue reads passes. And it is used
// only by the function it was verified for: one edited since runs its own code
// until it is ported again. Otherwise the function stays PHP.
//
// Loading this reads _build/kernels.php (written by build.php, used only
// while kernels.json is what it was built from); CPU extensions come from
// /proc/cpuinfo on Linux and sysctlbyname (through FFI) on macOS.

final class BfaNative
{
    const ARCH = ['x86_64' => 'x86_64', 'amd64' => 'x86_64', 'x64' => 'x86_64', 'aarch64' => 'aarch64',
                  'arm64' => 'aarch64'];
    // macOS reports CPU features through sysctl, under other names: [cpuinfo name, macOS name]. x86-64
    // names are words of machdep.cpu.{features,leaf7_features,extfeatures}; AArch64 names are
    // hw.optional.<name> keys set to 1. BFA's engine (toolchain.rs) uses the same tables.
    const DARWIN_X86 = [
        ['pni', 'SSE3'], ['ssse3', 'SSSE3'], ['sse4_1', 'SSE4.1'], ['sse4_2', 'SSE4.2'], ['popcnt', 'POPCNT'],
        ['cx16', 'CX16'], ['lahf_lm', 'LAHF'], ['movbe', 'MOVBE'], ['avx', 'AVX1.0'], ['avx2', 'AVX2'],
        ['fma', 'FMA'], ['f16c', 'F16C'], ['bmi1', 'BMI1'], ['bmi2', 'BMI2'], ['abm', 'LZCNT'],
        ['avx512f', 'AVX512F'], ['avx512dq', 'AVX512DQ'], ['avx512bw', 'AVX512BW'], ['avx512vl', 'AVX512VL'],
        ['avx512cd', 'AVX512CD'], ['avx512ifma', 'AVX512IFMA'], ['avx512vbmi', 'AVX512VBMI'], ['aes', 'AES'],
        ['pclmulqdq', 'PCLMULQDQ'], ['sha_ni', 'SHA'], ['adx', 'ADX'], ['rdrand', 'RDRAND'], ['rdseed', 'RDSEED'],
        ['3dnowprefetch', 'PREFETCHW'],
    ];
    const DARWIN_ARM = [
        ['asimddp', 'arm.FEAT_DotProd'], ['asimdhp', 'arm.FEAT_FP16'], ['fphp', 'arm.FEAT_FP16'],
        ['i8mm', 'arm.FEAT_I8MM'], ['bf16', 'arm.FEAT_BF16'], ['asimdrdm', 'arm.FEAT_RDM'],
        ['crc32', 'armv8_crc32'], ['crc32', 'arm.FEAT_CRC32'], ['atomics', 'arm.FEAT_LSE'],
        ['atomics', 'armv8_1_atomics'], ['aes', 'arm.FEAT_AES'], ['pmull', 'arm.FEAT_PMULL'],
        ['sha1', 'arm.FEAT_SHA1'], ['sha2', 'arm.FEAT_SHA256'], ['lrcpc', 'arm.FEAT_LRCPC'],
        ['sha3', 'arm.FEAT_SHA3'], ['sha3', 'armv8_2_sha3'], ['sha512', 'arm.FEAT_SHA512'],
        ['sha512', 'armv8_2_sha512'], ['jscvt', 'arm.FEAT_JSCVT'], ['fcma', 'arm.FEAT_FCMA'],
        ['fcma', 'armv8_3_compnum'], ['frint', 'arm.FEAT_FRINTTS'], ['sve', 'arm.FEAT_SVE'],
        ['sve2', 'arm.FEAT_SVE2'],
    ];

    private static array $kernels = [];  // by the bfa_native/ they are in: a program may use several ported projects
    private static array $status = [];
    private static ?array $features = null;
    private static array $keep = [];
    private static array $probed = [];

    /** Enable the kernels the bfa_native/ at $dir has for the functions defined in $file (called by its hook block). */
    public static function install(string $file, string $dir): void
    {
        if (getenv('BFA_DISABLE') === '1') {
            return;
        }
        try {
            $dir = realpath($dir);
            $path = realpath($file);
            if ($dir === false || $path === false || !str_starts_with($path, dirname($dir) . DIRECTORY_SEPARATOR)) {
                return;
            }
            $rel = str_replace(DIRECTORY_SEPARATOR, '/', substr($path, strlen(dirname($dir)) + 1));
            $source = null;
            foreach (self::kernels($dir) as $k) {
                if ($k['file'] === $rel && !isset(self::$status[$k['function']])) {
                    $source ??= str_replace("\r\n", "\n", (string)file_get_contents($path));
                    self::$status[$k['function']] = self::enable($k, $source, $dir);
                }
            }
        } catch (Throwable $e) {
            // never break the program: the functions stay PHP
        }
    }

    /** {function => {state, calls, fallbacks}} for every kernel of a file loaded so far. */
    public static function status(): array
    {
        $out = [];
        foreach (self::$status as $fn => $st) {
            $d = $st;
            if ($st['state'] === 'native') {
                [$d['calls'], $d['fallbacks']] = ($st['ext'] . '_stats')();
            }
            $out[$fn] = $d;
        }
        return $out;
    }

    private static function kernels(string $dir): array
    {
        if (isset(self::$kernels[$dir])) {
            return self::$kernels[$dir];
        }
        $built = "$dir/_build/kernels.php";
        if (is_file($built)) {
            $m = include $built;
            if (is_array($m) && ($m['source'] ?? null) === sha1_file("$dir/kernels.json")) {
                return self::$kernels[$dir] = $m['kernels'];
            }
        }
        // not built, or kernels.json changed since (without 'text', enable() turns nothing on)
        $m = json_decode((string)file_get_contents("$dir/kernels.json"), true);
        return self::$kernels[$dir] = $m['kernels'] ?? [];
    }

    /** Whether the function still reads as it did when its kernel was verified: every call of the kernel in
     *  the file's $source is in the hook block of such a copy. */
    private static function unedited(string $source, array $k): bool
    {
        $calls = substr_count($source, '\\' . $k['ext'] . '(');
        return $calls > 0 && $calls === substr_count($source, "\n" . $k['text']);
    }

    private static function machine(): array
    {
        $m = strtolower(php_uname('m'));
        $os = PHP_OS_FAMILY === 'Darwin' ? 'macos' : (PHP_OS_FAMILY === 'Linux' ? 'linux' : strtolower(PHP_OS_FAMILY));
        return [self::ARCH[$m] ?? $m, $os];
    }

    private static function features(): array
    {
        if (self::$features !== null) {
            return self::$features;
        }
        $feats = [];
        $info = @file_get_contents('/proc/cpuinfo');
        if (is_string($info) && preg_match('/^(?:flags|Features)\s*:(.*)$/m', $info, $mm)) {
            $feats = preg_split('/\s+/', trim($mm[1]));
        } elseif (self::machine()[1] === 'macos' && extension_loaded('ffi')) {
            $feats = self::darwinFeatures(self::machine()[0]);
        }
        return self::$features = $feats;
    }

    private static function darwinFeatures(string $arch): array
    {
        try {
            $ffi = FFI::cdef('int sysctlbyname(const char *name, void *oldp, size_t *oldlenp, void *newp, size_t newlen);');
        } catch (Throwable $e) {
            return [];
        }
        $get = static function (string $name) use ($ffi): ?string {
            $buf = FFI::new('char[4096]');
            $len = FFI::new('size_t');
            $len->cdata = 4096;
            if ($ffi->sysctlbyname($name, $buf, FFI::addr($len), null, 0) !== 0) {
                return null;
            }
            return FFI::string($buf, $len->cdata);
        };
        $out = [];
        if ($arch === 'x86_64') {
            $words = [];
            foreach (['machdep.cpu.features', 'machdep.cpu.leaf7_features', 'machdep.cpu.extfeatures'] as $n) {
                $v = $get($n);
                if ($v !== null) {
                    $words = array_merge($words, preg_split('/\s+/', strtoupper(trim(explode("\0", $v)[0]))));
                }
            }
            foreach (self::DARWIN_X86 as [$f, $key]) {
                if (in_array($key, $words, true)) {
                    $out[] = $f;
                }
            }
        } else {
            foreach (self::DARWIN_ARM as [$f, $key]) {
                $v = $get('hw.optional.' . $key);
                if ($v !== null && strlen($v) >= 1) {
                    $n = 0;
                    foreach (array_reverse(str_split($v)) as $b) {
                        $n = ($n << 8) | ord($b);
                    }
                    if ($n === 1) {
                        $out[] = $f;
                    }
                }
            }
        }
        return array_values(array_unique($out));
    }

    /** The kernel's state: "native" once its functions are registered and probed. */
    private static function enable(array $k, string $source, string $dir): array
    {
        $ext = $k['ext'];
        $t = $k['target'] ?? [];
        $here = self::machine();
        if ([$t['arch'] ?? null, $t['os'] ?? null] !== $here) {
            return ['state' => 'unsupported-cpu', 'missing' => ["{$t['arch']}/{$t['os']} (this is " . implode('/', $here) . ')']];
        }
        $missing = array_values(array_diff($t['features'] ?? [], self::features()));
        if ($missing) {
            // never run instructions this CPU may not have
            return ['state' => 'unsupported-cpu', 'missing' => $missing];
        }
        if (!isset($k['text'])) {
            return ['state' => 'not built (run php bfa_native/build.php)', 'ext' => $ext];
        }
        $php = $k['php'];
        if (intdiv(PHP_VERSION_ID, 100) !== ($php['minor'] ?? -1) || PHP_ZTS || PHP_DEBUG || PHP_INT_SIZE !== 8) {
            return ['state' => 'unsupported PHP: verified with ' . ($php['build'] ?? '?')
                . ', this is ' . PHP_VERSION . (PHP_ZTS ? ' ZTS' : '') . (PHP_DEBUG ? ' debug' : '')];
        }
        if (!self::unedited($source, $k)) {
            return ['state' => 'edited since its kernel was verified: runs as PHP'];
        }
        if (!function_exists($ext)) {
            $lib = "$dir/_build/$ext.so";
            if (!is_file($lib)) {
                return ['state' => 'not built (run php bfa_native/build.php)', 'ext' => $ext];
            }
            if (getenv('USE_ZEND_ALLOC') === '0') {
                // functions registered at run time need the engine's fast request shutdown
                return ['state' => 'not loaded: USE_ZEND_ALLOC=0 (load it with extension= instead)', 'ext' => $ext];
            }
            if (!extension_loaded('ffi')) {
                return ['state' => 'not loaded: no FFI (load it with extension= instead)', 'ext' => $ext];
            }
            try {
                $ffi = FFI::cdef("int {$ext}_register(const char *path, long version);", $lib);
                $rc = $ffi->{$ext . '_register'}($lib, PHP_VERSION_ID);
            } catch (Throwable $e) {
                return ['state' => 'not loaded: ' . $e->getMessage(), 'ext' => $ext];
            }
            self::$keep[] = $ffi;
            if ($rc !== 0) {
                return ['state' => "not loaded: the glue refused this PHP (code $rc)", 'ext' => $ext];
            }
        }
        $why = self::$probed[$ext] ??= (self::probe($ext, $k['id']) ?? '');
        if ($why !== '') {
            return ['state' => "probe failed: $why", 'ext' => $ext];
        }
        define(sprintf('BFA_NATIVE%s_%08x', $ext, $k['id']), true);
        return ['state' => 'native', 'ext' => $ext];
    }

    /** The glue's self-test: every layout it reads, on live values; and that it is the glue of the function
     *  $id names (its text's CRC-32), not of an older one PHP loaded at startup. */
    private static function probe(string $ext, int $id): ?string
    {
        $fn = $ext . '_probe';
        if (!function_exists($fn) || !function_exists($ext . '_stats')) {
            return "$fn is missing";
        }
        $ys = [0.5, 7];
        $copy = $ys;
        $r = $fn(1.5, 7, true, 'ab', [2.5, -3], $ys);
        if ($r !== ($id << 8 | 42)) {
            return ($r & 0xff) === 42 ? 'PHP loaded an older build of it: restart PHP' : 'check ' . var_export($r, true);
        }
        if ($ys !== [4.25, 7] || $copy !== [0.5, 7]) {
            return 'writing through a reference did not separate the array';
        }
        $ps = (new ReflectionFunction($fn))->getParameters();
        if (count($ps) !== 6 || !$ps[5]->isPassedByReference() || $ps[0]->isPassedByReference()) {
            return 'argument info is not what the glue declared';
        }
        return null;
    }
}
