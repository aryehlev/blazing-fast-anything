<?php
// BFA's PHP adapter prepends this file (`php -d auto_prepend_file=...`) to
// a workload it profiles or whose arguments it captures. The workload runs
// as itself, in a process of its own; nothing is installed.
//
// BFA_PHP_INSTRUMENT names a JSON file: {mode, out, main, files: {path: {sha1,
// edits: [[offset, text], ...]}}, limit, max_elems, seed}. A `file` stream
// wrapper serves those project files with the edits applied (the adapter
// computed them: a call at the top of each function body, a `finally` at its
// end, all on the same lines), when the file on disk is still the one the
// edits were made for. Everything else is passed through to the real file
// system. The results go to `out` as JSON at shutdown.
//
// PHP opens the script it was started with before this file runs, so past the
// wrapper. If `main` names it, this file includes it instead, as its last act.

final class BfaInstrumentStream
{
    /** @var resource|null */
    public $context;
    /** @var resource|null */
    private $h;
    /** @var resource|null */
    private $d;
    public static array $files = [];
    public static ?string $main = null;

    private static function off(): void
    {
        stream_wrapper_restore('file');
    }

    private static function on(): void
    {
        stream_wrapper_unregister('file');
        stream_wrapper_register('file', self::class);
    }

    private static function wrap(callable $f)
    {
        self::off();
        try {
            return $f();
        } finally {
            self::on();
        }
    }

    public function stream_open(string $path, string $mode, int $options, ?string &$opened): bool
    {
        return self::wrap(function () use ($path, $mode, $options, &$opened) {
            $real = ($mode[0] === 'r' && !str_contains($mode, '+')) ? realpath($path) : false;
            if ($real !== false && isset(self::$files[$real])) {
                $src = file_get_contents($real);
                $spec = self::$files[$real];
                if ($src !== false && sha1($src) === $spec['sha1']) {
                    $edits = $spec['edits'];
                    usort($edits, static fn($a, $b) => $b[0] <=> $a[0]);
                    foreach ($edits as [$at, $text]) {
                        $src = substr($src, 0, $at) . $text . substr($src, $at);
                    }
                    if ($real === self::$main) {
                        // In an included file, a first line `#!...` would be output. The lines keep their numbers.
                        $src = preg_replace('/^#![^\n]*\n<\?php(?=\s)/i', "<?php\n", $src, 1);
                    }
                    $this->h = fopen('php://memory', 'w+b');
                    fwrite($this->h, $src);
                    rewind($this->h);
                    $opened = $real;
                    return true;
                }
            }
            $use = ($options & STREAM_USE_PATH) !== 0;
            $h = $this->context !== null ? @fopen($path, $mode, $use, $this->context) : @fopen($path, $mode, $use);
            if ($h === false) {
                if ($options & STREAM_REPORT_ERRORS) {
                    trigger_error("fopen($path): Failed to open stream", E_USER_WARNING);
                }
                return false;
            }
            $this->h = $h;
            if ($use) {
                $opened = stream_get_meta_data($h)['uri'] ?? $path;
            }
            return true;
        });
    }

    public function stream_read(int $n)
    {
        return fread($this->h, $n);
    }

    public function stream_write(string $data)
    {
        return fwrite($this->h, $data);
    }

    public function stream_eof(): bool
    {
        return feof($this->h);
    }

    public function stream_tell()
    {
        return ftell($this->h);
    }

    public function stream_seek(int $offset, int $whence): bool
    {
        return fseek($this->h, $offset, $whence) === 0;
    }

    public function stream_flush(): bool
    {
        return fflush($this->h);
    }

    public function stream_close(): void
    {
        if (is_resource($this->h)) {
            fclose($this->h);
        }
    }

    public function stream_stat()
    {
        return fstat($this->h);
    }

    public function stream_truncate(int $size): bool
    {
        return ftruncate($this->h, $size);
    }

    public function stream_lock(int $op): bool
    {
        return flock($this->h, $op);
    }

    public function stream_set_option(int $option, int $a, ?int $b): bool
    {
        if ($option === STREAM_OPTION_BLOCKING) {
            return stream_set_blocking($this->h, (bool)$a);
        }
        if ($option === STREAM_OPTION_READ_TIMEOUT) {
            return stream_set_timeout($this->h, $a, (int)$b);
        }
        if ($option === STREAM_OPTION_WRITE_BUFFER) {
            return stream_set_write_buffer($this->h, $b ?? 0) === 0;
        }
        return false;
    }

    public function stream_cast(int $as)
    {
        return $this->h;
    }

    public function stream_metadata(string $path, int $option, $value): bool
    {
        return self::wrap(static function () use ($path, $option, $value) {
            switch ($option) {
                case STREAM_META_TOUCH:
                    return empty($value) ? touch($path) : touch($path, $value[0], $value[1]);
                case STREAM_META_OWNER_NAME:
                case STREAM_META_OWNER:
                    return chown($path, $value);
                case STREAM_META_GROUP_NAME:
                case STREAM_META_GROUP:
                    return chgrp($path, $value);
                case STREAM_META_ACCESS:
                    return chmod($path, $value);
            }
            return false;
        });
    }

    public function url_stat(string $path, int $flags)
    {
        return self::wrap(static function () use ($path, $flags) {
            if ($flags & STREAM_URL_STAT_QUIET) {
                if (!file_exists($path) && !is_link($path)) {
                    return false;
                }
                return ($flags & STREAM_URL_STAT_LINK) ? @lstat($path) : @stat($path);
            }
            return ($flags & STREAM_URL_STAT_LINK) ? lstat($path) : stat($path);
        });
    }

    public function unlink(string $path): bool
    {
        return self::wrap(fn() => $this->context !== null ? unlink($path, $this->context) : unlink($path));
    }

    public function rename(string $from, string $to): bool
    {
        return self::wrap(fn() => $this->context !== null ? rename($from, $to, $this->context) : rename($from, $to));
    }

    public function mkdir(string $path, int $mode, int $options): bool
    {
        $rec = ($options & STREAM_MKDIR_RECURSIVE) !== 0;
        return self::wrap(fn() => $this->context !== null ? mkdir($path, $mode, $rec, $this->context)
            : mkdir($path, $mode, $rec));
    }

    public function rmdir(string $path, int $options): bool
    {
        return self::wrap(fn() => $this->context !== null ? rmdir($path, $this->context) : rmdir($path));
    }

    public function dir_opendir(string $path, int $options): bool
    {
        $d = self::wrap(fn() => $this->context !== null ? opendir($path, $this->context) : opendir($path));
        if ($d === false) {
            return false;
        }
        $this->d = $d;
        return true;
    }

    public function dir_readdir()
    {
        return readdir($this->d);
    }

    public function dir_rewinddir(): bool
    {
        rewinddir($this->d);
        return true;
    }

    public function dir_closedir(): bool
    {
        closedir($this->d);
        return true;
    }
}

/**
 * Call statistics: enter/leave pairs with nanosecond clocks.
 *
 * Noting a call down takes longer than many a function does, and the program stands still meanwhile: `$lost` is what it
 * took so far, and the program's time is the clock's without it. What is before the first look at the clock and after
 * the last one is measured on an empty function first, as a multiple of what the note of a call's end takes, because a
 * machine's speed can change while a program runs: `$inner` is the part between the notes of a call's start and end,
 * `$outer` all of it (in 1/1024).
 */
final class BfaProf
{
    public static array $calls = [];
    public static array $self = [];
    public static array $total = [];
    public static array $depth = [];
    public static array $callers = [];
    public static array $stack = [];   // [id, start, child time]
    public static int $lost = 0;
    private static int $ends = 0;
    private static int $within = 0;
    private static int $inner = 0;
    private static int $outer = 0;

    public static function e(int $id): void
    {
        $since = hrtime(true);
        $top = self::$stack ? self::$stack[count(self::$stack) - 1][0] : null;
        self::$calls[$id] = (self::$calls[$id] ?? 0) + 1;
        if ($top !== null && count(self::$callers[$id] ?? []) < 16) {
            self::$callers[$id][$top] = true;
        }
        self::$depth[$id] = (self::$depth[$id] ?? 0) + 1;
        self::$stack[] = [$id, $since - self::$lost, 0];
        self::$lost += hrtime(true) - $since;
    }

    public static function x(int $id): void
    {
        $since = hrtime(true);
        $top = array_pop(self::$stack);
        if ($top === null) {
            return;
        }
        [$tid, $start, $child] = $top;
        $el = $since - self::$lost - $start - self::$within;
        self::$self[$tid] = (self::$self[$tid] ?? 0) + $el - $child;
        self::$depth[$tid]--;
        if (self::$depth[$tid] === 0) {
            self::$total[$tid] = (self::$total[$tid] ?? 0) + $el;
        }
        if (self::$stack) {
            self::$stack[count(self::$stack) - 1][2] += $el;
        }
        $spent = hrtime(true) - $since;
        self::$ends += $spent;
        self::$within = $spent * self::$inner >> 10;
        self::$lost += $spent + ($spent * self::$outer >> 10);
    }

    private static function plain($x)
    {
        return $x;
    }

    private static function noted($x)
    {
        \BfaProf::e(-1);
        try {
            return $x;
        } finally {
            \BfaProf::x(-1);
        }
    }

    /** The middle of some rounds, called by a function that is noted too, as most are. */
    public static function measure(): void
    {
        $inner = $outer = [];
        for ($round = 0; $round < 15; $round++) {
            self::e(-2);
            $since = hrtime(true);
            for ($i = 0; $i < 500; $i++) {
                self::plain($i);
            }
            $plain = hrtime(true) - $since;
            self::$self = [];
            self::$lost = self::$ends = 0;
            $since = hrtime(true);
            for ($i = 0; $i < 500; $i++) {
                self::noted($i);
            }
            $rest = hrtime(true) - $since - self::$lost - $plain;
            self::$stack = [];
            $inner[] = max(0, intdiv(self::$self[-1] << 10, max(1, self::$ends)));
            $outer[] = max(0, intdiv($rest << 10, max(1, self::$ends)));
        }
        sort($inner);
        sort($outer);
        [self::$inner, self::$outer] = [$inner[7], $outer[7]];
        self::$calls = self::$self = self::$total = self::$depth = self::$callers = [];
        self::$lost = self::$within = 0;
    }
}

/** Arguments of real calls, encoded on entry, reservoir-sampled per function. */
final class BfaCap
{
    public static int $limit = 160;
    public static int $maxElems = 65536;
    public static int $rng = 1;
    public static array $samples = [];
    public static array $seen = [];
    public static array $skipped = [];
    public static array $distinct = [];

    private static function rand(int $n): int
    {
        // xorshift64*, so the workload's own mt_rand() sequence is untouched
        $x = self::$rng;
        $x ^= ($x << 13);
        $x ^= (($x >> 7) & 0x01FFFFFFFFFFFFFF);
        $x ^= ($x << 17);
        self::$rng = $x;
        return (int)((($x >> 1) & PHP_INT_MAX) % $n);
    }

    private static function size($v, int $limit): int
    {
        if (is_array($v)) {
            $n = 1;
            foreach ($v as $x) {
                $n += self::size($x, $limit);
                if ($n > $limit) {
                    return $n;
                }
            }
            return $n;
        }
        return is_string($v) ? 1 + intdiv(strlen($v), 8) : 1;
    }

    public static function enc($v, int $depth = 0)
    {
        if ($v === null || is_bool($v)) {
            return $v;
        }
        if (is_int($v)) {
            return ($v <= 9007199254740992 && $v >= -9007199254740992) ? $v : ['i' => (string)$v];
        }
        if (is_float($v)) {
            return ['f' => bin2hex(pack('E', $v))];
        }
        if (is_string($v)) {
            return ['b' => bin2hex($v)];
        }
        if (is_array($v) && $depth < 64) {
            if (array_is_list($v)) {
                $r = [];
                foreach ($v as $x) {
                    $e = self::enc($x, $depth + 1);
                    if ($e === false) {
                        return false;
                    }
                    $r[] = $e;
                }
                return $r;
            }
            $d = [];
            foreach ($v as $k => $x) {
                $e = self::enc($x, $depth + 1);
                if ($e === false) {
                    return false;
                }
                $d[] = [self::enc($k), $e];
            }
            return ['d' => $d];
        }
        return false;   // objects, resources: not replayable
    }

    public static function r(int $id, array $args): void
    {
        $total = 0;
        foreach ($args as $a) {
            $total += self::size($a, self::$maxElems + 1);
        }
        $e = $total <= self::$maxElems ? self::enc($args) : false;
        if ($e === false) {
            self::$skipped[$id] = (self::$skipped[$id] ?? 0) + 1;
            return;
        }
        $seen = self::$seen[$id] = (self::$seen[$id] ?? 0) + 1;
        if (count(self::$distinct[$id] ?? []) < 100000) {
            self::$distinct[$id][md5(json_encode($e))] = true;
        }
        if (count(self::$samples[$id] ?? []) < self::$limit) {
            self::$samples[$id][] = $e;
        } else {
            $j = self::rand($seen);
            if ($j < self::$limit) {
                self::$samples[$id][$j] = $e;
            }
        }
    }
}

(static function () {
    $cfgPath = getenv('BFA_PHP_INSTRUMENT');
    if ($cfgPath === false || $cfgPath === '') {
        return;
    }
    $cfg = json_decode((string)file_get_contents($cfgPath), true);
    BfaInstrumentStream::$files = $cfg['files'];
    BfaInstrumentStream::$main = $cfg['main'] ?? null;
    BfaCap::$limit = (int)($cfg['limit'] ?? 160);
    BfaCap::$maxElems = (int)($cfg['max_elems'] ?? 65536);
    BfaCap::$rng = ((int)($cfg['seed'] ?? 0) * 2654435761 + 88172645463325252) | 1;
    if ($cfg['mode'] === 'profile') {
        BfaProf::measure();
    }
    $t0 = hrtime(true);
    register_shutdown_function(static function () use ($cfg, $t0) {
        stream_wrapper_restore('file');
        while (BfaProf::$stack) {
            BfaProf::x(0);      // `exit` was called in it
        }
        $wall = (hrtime(true) - $t0 - BfaProf::$lost) / 1e9;
        if ($cfg['mode'] === 'profile') {
            $out = ['wall_s' => $wall, 'calls' => BfaProf::$calls, 'self' => BfaProf::$self,
                    'total' => BfaProf::$total,
                    'callers' => array_map(static fn($c) => array_keys($c), BfaProf::$callers)];
        } else {
            $out = ['wall_s' => $wall, 'samples' => BfaCap::$samples, 'calls' => BfaCap::$seen,
                    'skipped' => BfaCap::$skipped,
                    'distinct' => array_map('count', BfaCap::$distinct)];
        }
        file_put_contents($cfg['out'], json_encode($out, JSON_PRESERVE_ZERO_FRACTION));
    });
    stream_wrapper_unregister('file');
    stream_wrapper_register('file', BfaInstrumentStream::class);
})();

if (BfaInstrumentStream::$main !== null) {
    require BfaInstrumentStream::$main;
    exit;
}
