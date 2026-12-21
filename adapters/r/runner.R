# BFA runner for R: runs the project's code for BFA's R adapter
# (bfa_adapter.py). The protocol is in adapters/common/bfa_host.py: JSON lines
# on the file descriptors named by BFA_RUNNER_FDS; whatever user code prints
# goes to the adapter's stderr. The adapter enforces timeouts by killing this
# process, so nothing here interrupts user code.
#
# Base R only (no jsonlite): the JSON codec below keeps every value exact.
# Doubles cross as their IEEE bit patterns ({"f": "<16 hex digits>"}), read
# and written with readBin/writeBin; arrays of doubles or integers are
# decoded in one vectorised pass. R integers are 32-bit: a JSON number that
# does not fit becomes a double, and -2147483648 is NA_integer_ (the same
# bits), so NA round-trips.
#
# The runner's own functions live in an environment whose parent is the
# base environment, so user code that masks base functions in the global
# environment (`"+" <- ...`, `length <- ...`) cannot change what the runner
# does. User code is sourced into the global environment, as `source()`
# does by default.

local({
  B <- new.env(parent = baseenv())
  evalq(envir = B, {
    B <- environment()

    INT_MIN <- -2147483648
    JRE <- paste0('\\{\\s*"f"\\s*:\\s*"[0-9a-fA-F]{16}"\\s*\\}', '|"(?:[^"\\\\]|\\\\.)*"',
                  '|-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?(?:[eE][-+]?[0-9]+)?', '|true|false|null|[][{}:,]')

    # ------------------------------------------------------------ JSON in
    hex2dbl <- function(h) {
      if (!length(h)) return(numeric(0))
      s <- paste(h, collapse = "")
      k <- seq.int(1L, nchar(s), 2L)
      readBin(as.raw(strtoi(substring(s, k, k + 1L), 16L)), "double", n = length(h), size = 8L, endian = "big")
    }

    hex2raw <- function(h) {
      if (!nzchar(h)) return(raw(0))
      k <- seq.int(1L, nchar(h), 2L)
      as.raw(strtoi(substring(h, k, k + 1L), 16L))
    }

    num2r <- function(v) {
      v <- as.numeric(v)
      if (all(v == floor(v) & v >= INT_MIN & v <= 2147483647)) {
        out <- integer(length(v))
        na <- v == INT_MIN
        out[!na] <- as.integer(v[!na])
        out[na] <- NA_integer_
        return(out)
      }
      v
    }

    unescape <- function(s) {
      m <- gregexpr("\\\\(u[0-9a-fA-F]{4}|.)", s, perl = TRUE)[[1L]]
      if (m[1L] < 0L) return(s)
      starts <- as.integer(m)
      lens <- attr(m, "match.length")
      out <- character(0)
      pos <- 1L
      pend <- NULL     # a high surrogate waiting for its pair
      for (k in seq_along(starts)) {
        out <- c(out, substr(s, pos, starts[k] - 1L))
        e <- substr(s, starts[k] + 1L, starts[k] + lens[k] - 1L)
        if (substr(e, 1L, 1L) == "u" && nchar(e) == 5L) {
          cp <- strtoi(substr(e, 2L, 5L), 16L)
          if (cp >= 0xD800 && cp <= 0xDBFF) {
            pend <- cp
            pos <- starts[k] + lens[k]
            next
          }
          if (cp >= 0xDC00 && cp <= 0xDFFF && !is.null(pend)) cp <- 0x10000 + (pend - 0xD800) * 1024 + (cp - 0xDC00)
          pend <- NULL
          out <- c(out, intToUtf8(cp))
        } else {
          out <- c(out, switch(e, n = "\n", t = "\t", r = "\r", b = "\b", f = "\f", e))
        }
        pos <- starts[k] + lens[k]
      }
      out <- c(out, substr(s, pos, nchar(s)))
      r <- paste(out, collapse = "")
      Encoding(r) <- "UTF-8"
      r
    }

    # The request as R values: objects are named lists, arrays are lists,
    # except arrays of only floats or only integers, which are vectors.
    jparse <- function(line) {
      tk <- regmatches(line, gregexpr(JRE, line, perl = TRUE))[[1L]]
      n <- length(tk)
      ch <- substr(tk, 1L, 1L)
      isF <- ch == "{" & nchar(tk) > 1L
      isN <- grepl("^[-0-9]", tk)
      isC <- ch == ","
      bad <- which(!(isF | isN | isC))
      nxt <- bad[findInterval(seq_len(n) - 1L, bad) + 1L]
      pos <- 1L
      value <- function() {
        t <- tk[pos]
        c1 <- ch[pos]
        if (isF[pos]) {
          pos <<- pos + 1L
          return(hex2dbl(sub('.*"([0-9a-fA-F]{16})".*', "\\1", t)))
        }
        if (isN[pos]) {
          pos <<- pos + 1L
          return(num2r(t))
        }
        if (c1 == '"') {
          pos <<- pos + 1L
          s <- substr(t, 2L, nchar(t) - 1L)
          if (grepl("\\", s, fixed = TRUE)) return(unescape(s))
          Encoding(s) <- "UTF-8"
          return(s)
        }
        if (t == "true" || t == "false") {
          pos <<- pos + 1L
          return(t == "true")
        }
        if (t == "null") {
          pos <<- pos + 1L
          return(NULL)
        }
        if (t == "[") {
          pos <<- pos + 1L
          if (tk[pos] == "]") {
            pos <<- pos + 1L
            return(list())
          }
          j <- nxt[pos]
          if (!is.na(j) && tk[j] == "]" && j > pos) {
            idx <- seq.int(pos, j - 1L)
            idx <- idx[!isC[idx]]
            if (all(isF[idx])) {
              pos <<- j + 1L
              return(hex2dbl(sub('.*"([0-9a-fA-F]{16})".*', "\\1", tk[idx])))
            }
            if (all(isN[idx])) {
              pos <<- j + 1L
              return(num2r(tk[idx]))
            }
          }
          out <- vector("list", 8L)
          k <- 0L
          repeat {
            k <- k + 1L
            if (k > length(out)) length(out) <- 2L * length(out)
            v <- value()
            if (!is.null(v)) out[[k]] <- v
            sep <- tk[pos]
            pos <<- pos + 1L
            if (sep == "]") break
          }
          return(out[seq_len(k)])
        }
        if (t == "{") {
          pos <<- pos + 1L
          out <- list()
          if (tk[pos] == "}") {
            pos <<- pos + 1L
            return(structure(list(), names = character(0)))
          }
          repeat {
            key <- value()
            pos <<- pos + 1L   # ':'
            v <- value()
            out[key] <- list(v)
            sep <- tk[pos]
            pos <<- pos + 1L
            if (sep == "}") break
          }
          return(out)
        }
        stop("bad JSON token ", t)
      }
      value()
    }

    # An argument as R value: the shape decides, `type` only types an empty array.
    dec <- function(x, type = "") {
      if (is.null(x)) return(NULL)
      if (!is.list(x)) return(x)
      nm <- names(x)
      if (is.null(nm)) {
        if (!length(x)) {
          return(switch(type, "slice<i32>" = integer(0), "slice<u8>" = raw(0), "slice<bool>" = logical(0),
                        numeric(0)))
        }
        el <- lapply(x, dec)
        if (all(vapply(el, function(e) is.atomic(e) && length(e) == 1L && is.null(attributes(e)), TRUE))) {
          return(unlist(el))
        }
        return(el)
      }
      if (!length(nm)) return(list())
      key <- nm[1L]
      switch(key,
             f = hex2dbl(x$f),
             i = as.numeric(x$i),
             b = hex2raw(x$b),
             ba = hex2raw(x$ba),
             t = lapply(x$t, dec),
             set = lapply(x$set, dec),
             fset = lapply(x$fset, dec),
             d = {
               ks <- vapply(x$d, function(p) as.character(dec(p[[1L]])), "")
               vs <- lapply(x$d, function(p) dec(p[[2L]]))
               names(vs) <- ks
               vs
             },
             stop("value is not replayable (", key, ")"))
    }

    # ----------------------------------------------------------- JSON out
    jstr <- function(s) {
      s <- enc2utf8(as.character(s))
      s[is.na(s)] <- "NA"
      s <- iconv(s, "UTF-8", "UTF-8", sub = "?")
      s <- gsub("\\", "\\\\", s, fixed = TRUE)
      s <- gsub("\"", "\\\"", s, fixed = TRUE)
      s <- gsub("\n", "\\n", s, fixed = TRUE)
      s <- gsub("\r", "\\r", s, fixed = TRUE)
      s <- gsub("\t", "\\t", s, fixed = TRUE)
      ctl <- grepl("[\001-\037]", s, useBytes = TRUE)
      if (any(ctl)) {
        s[ctl] <- vapply(s[ctl], function(x) {
          cps <- utf8ToInt(x)
          paste(ifelse(cps < 32L, sprintf("\\u%04x", cps), vapply(cps, intToUtf8, "")), collapse = "")
        }, "")
      }
      paste0("\"", s, "\"")
    }

    dbl2hex <- function(x) {
      if (!length(x)) return(character(0))
      h <- as.character(writeBin(as.double(x), raw(), size = 8L, endian = "big"))
      n <- length(x)
      k <- seq.int(1L, 8L * n, 8L)
      paste0(h[k], h[k + 1L], h[k + 2L], h[k + 3L], h[k + 4L], h[k + 5L], h[k + 6L], h[k + 7L])
    }

    J <- function(text) structure(text, class = "bfa_json")

    repr <- function(x) {
      r <- tryCatch(paste(deparse(x, nlines = 4L, width.cutoff = 200L), collapse = " "), error = function(e) "?")
      paste0("{\"r\":", jstr(substr(r, 1L, 200L)), ",\"ty\":", jstr(paste(class(x), collapse = "/")), "}")
    }

    # An R value in BFA's value encoding.
    jval <- function(x, depth = 0L) {
      if (is.null(x)) return("null")
      if (depth > 64L) return(repr(NULL))
      at <- attributes(x)
      if (is.list(x) && !is.object(x) && (is.null(at) || identical(names(at), "names"))) {
        parts <- vapply(x, jval, "", depth = depth + 1L)
        if (is.null(at)) return(paste0("{\"t\":[", paste(parts, collapse = ","), "]}"))
        return(paste0("{\"d\":[", paste0("[", jstr(names(x)), ",", parts, "]", collapse = ","), "]}"))
      }
      if (!is.null(at)) return(repr(x))
      if (!length(x) && typeof(x) %in% c("double", "integer", "logical", "character")) return("[]")
      switch(typeof(x),
             double = {
               h <- paste0("{\"f\":\"", dbl2hex(x), "\"}")
               if (length(x) == 1L) h else paste0("[", paste(h, collapse = ","), "]")
             },
             integer = {
               s <- ifelse(is.na(x), "-2147483648", as.character(x))
               if (length(x) == 1L) s else paste0("[", paste(s, collapse = ","), "]")
             },
             logical = {
               s <- ifelse(is.na(x), "{\"r\":\"NA\",\"ty\":\"logical\"}", ifelse(x, "true", "false"))
               if (length(x) == 1L) s else paste0("[", paste(s, collapse = ","), "]")
             },
             character = {
               s <- ifelse(is.na(x), "{\"r\":\"NA_character_\",\"ty\":\"character\"}", jstr(x))
               if (length(x) == 1L) s else paste0("[", paste(s, collapse = ","), "]")
             },
             raw = paste0("{\"b\":\"", paste(as.character(x), collapse = ""), "\"}"),
             repr(x))
    }

    # Protocol structures: named lists are objects, other lists arrays.
    jplain <- function(x) {
      if (inherits(x, "bfa_json")) return(unclass(x))
      if (is.null(x)) return("null")
      if (is.list(x)) {
        nm <- names(x)
        if (!length(x)) return(if (is.null(nm)) "[]" else "{}")
        parts <- vapply(x, jplain, "")
        if (!is.null(nm)) return(paste0("{", paste0(jstr(nm), ":", parts, collapse = ","), "}"))
        return(paste0("[", paste(parts, collapse = ","), "]"))
      }
      one <- function(v) {
        if (is.character(v)) return(jstr(v))
        if (is.logical(v)) return(if (is.na(v)) "null" else if (v) "true" else "false")
        if (is.na(v) || !is.finite(v)) return("null")
        if (is.integer(v)) return(as.character(v))
        sprintf("%.17g", v)
      }
      if (length(x) == 1L && is.null(names(x))) return(one(x))
      parts <- vapply(seq_along(x), function(k) one(x[[k]]), "")
      if (!is.null(names(x))) return(paste0("{", paste0(jstr(names(x)), ":", parts, collapse = ","), "}"))
      paste0("[", paste(parts, collapse = ","), "]")
    }

    # ------------------------------------------------------------- parsing
    # A file's expressions as JSON: symbols {"s"}, calls {"c": [head, args],
    # "n": [arg names], "l": line}, constants {"d": hex} (double), {"i"}
    # (integer), {"lg"}, {"str"}, {"null"}, formals {"fl": [[name, default]]},
    # the empty argument {"m": 1}. Lines come from the srcrefs of `{` blocks.
    is_empty <- function(lst, k) identical(lst[[k]], quote(expr = ))

    lang2j <- function(x, line) {
      if (is.symbol(x)) return(paste0("{\"s\":", jstr(as.character(x)), "}"))
      if (is.pairlist(x) && !is.null(x)) {
        nm <- names(x)
        parts <- vapply(seq_along(x), function(k) {
          d <- if (is_empty(x, k)) "{\"m\":1}" else lang2j(x[[k]], line)
          paste0("[", jstr(nm[k]), ",", d, "]")
        }, "")
        return(paste0("{\"fl\":[", paste(parts, collapse = ","), "]}"))
      }
      if (is.call(x)) {
        lst <- as.list(x)
        refs <- attr(x, "srcref")
        brace <- identical(lst[[1L]], as.name("{"))
        parts <- character(length(lst))
        for (k in seq_along(lst)) {
          if (is_empty(lst, k)) {
            parts[k] <- "{\"m\":1}"
            next
          }
          el <- lst[[k]]
          if (inherits(el, "srcref")) {
            parts[k] <- "null"
            next
          }
          ln <- line
          if (brace && !is.null(refs) && k <= length(refs)) ln <- as.integer(refs[[k]][1L])
          parts[k] <- lang2j(el, ln)
        }
        nm <- names(lst)
        out <- paste0("{\"c\":[", paste(parts, collapse = ","), "],\"l\":", line)
        if (!is.null(nm) && any(nzchar(nm))) out <- paste0(out, ",\"n\":[", paste(jstr(nm), collapse = ","), "]")
        return(paste0(out, "}"))
      }
      if (is.null(x)) return("{\"null\":1}")
      if (length(x) != 1L || !is.null(attributes(x))) return(paste0("{\"other\":", jstr(typeof(x)), "}"))
      switch(typeof(x),
             double = paste0("{\"d\":\"", dbl2hex(x), "\"}"),
             integer = if (is.na(x)) "{\"i\":null}" else paste0("{\"i\":", x, "}"),
             logical = paste0("{\"lg\":", if (is.na(x)) "null" else if (x) "true" else "false", "}"),
             character = paste0("{\"str\":", jstr(x), "}"),
             paste0("{\"other\":", jstr(typeof(x)), "}"))
    }

    m_parse <- function(p) {
      exprs <- parse(file = file.path(root, p$file), keep.source = TRUE, encoding = "UTF-8")
      refs <- attr(exprs, "srcref")
      items <- vapply(seq_along(exprs), function(k) {
        r <- refs[[k]]
        paste0("{\"line\":", r[1L], ",\"end\":", r[3L], ",\"node\":", lang2j(exprs[[k]], as.integer(r[1L])), "}")
      }, "")
      list(exprs = J(paste0("[", paste(items, collapse = ","), "]")))
    }

    # ----------------------------------------------------------- functions
    loaded <- character(0)
    load_file <- function(file) {
      if (is.null(file) || !nzchar(file) || file %in% loaded) return(invisible())
      loaded <<- c(loaded, file)
      quiet(sys.source(file.path(root, file), envir = globalenv(), keep.source = FALSE))
    }

    quiet <- function(expr) {
      sink(nullfile())
      on.exit(sink())
      expr
    }

    lookup <- function(fn) {
      f <- get0(fn, envir = globalenv(), mode = "function")
      if (is.null(f)) stop("function ", fn, " is not defined")
      f
    }

    # A call `f(a1, ..., an)` evaluated where f and the arguments are bound:
    # arguments are already values, as after the native wrapper forced them.
    caller <- function(f, args) {
      e <- new.env(parent = baseenv())
      assign("f", f, envir = e)
      syms <- lapply(seq_along(args), function(k) as.name(paste0("a", k)))
      for (k in seq_along(args)) assign(paste0("a", k), args[[k]], envir = e)
      list(call = as.call(c(list(as.name("f")), syms)), env = e)
    }

    run_one <- function(cl) {
      r <- tryCatch(list(ret = eval(cl$call, cl$env)),
                    warning = function(w) list(error = class(w)[1L]),
                    error = function(e) list(error = class(e)[1L]))
      list(ret = if (is.null(r$error)) J(jval(r$ret)) else NULL, mut = list(), error = r$error, fallback = FALSE)
    }

    # The native wrapper the port installs (port/bfa_native.R), around `orig`:
    # the glue forces the arguments; NULL from it means "run the original".
    wrapper <- function(name, orig, call_addr) {
      e <- new.env(parent = baseenv())
      assign(name, orig, envir = e)
      syms <- lapply(names(formals(orig)), as.name)
      fallback <- as.call(c(list(as.name(name)), syms))
      miss <- Reduce(function(a, b) call("||", a, b), lapply(syms, function(s) call("missing", s)))
      native <- call(".Call", call_addr, quote(environment()))
      body <- bquote({
        if (.(miss)) return(.(fallback))
        r <- .(native)
        if (is.null(r)) .(fallback) else r
      })
      w <- function() NULL
      formals(w) <- formals(orig)
      body(w) <- body
      environment(w) <- e
      w
    }

    natives <- new.env(parent = emptyenv())
    impl_fn <- function(fn, file, impl) {
      load_file(file)
      orig <- lookup(fn)
      if (identical(impl$kind, "reference")) return(list(f = orig, stats = NULL))
      if (!identical(impl$kind, "native")) stop("unknown implementation ", impl$kind)
      key <- paste(fn, impl$lib)
      hit <- get0(key, envir = natives, inherits = FALSE)
      if (!is.null(hit)) return(hit)
      dll <- dyn.load(impl$lib, local = TRUE, now = TRUE)
      sym <- function(n) getNativeSymbolInfo(n, dll)$address
      ok <- .Call(sym("bfa_glue_bind"), environment(orig))
      if (!isTRUE(ok)) stop("the glue refused to bind ", fn)
      stats <- sym("bfa_glue_stats")
      hit <- list(f = wrapper(fn, orig, sym("bfa_glue_call")), stats = function() .Call(stats))
      assign(key, hit, envir = natives)
      hit
    }

    # ------------------------------------------------------------- kernels
    corpora <- new.env(parent = emptyenv())
    cases <- new.env(parent = emptyenv())

    as_args <- function(case, types) {
      if (!is.list(case)) case <- as.list(case)
      lapply(seq_along(case), function(k) dec(case[[k]], if (k <= length(types)) types[[k]] else ""))
    }

    m_hello <- function(p) {
      list(runtime = "R", version = paste(R.version$major, R.version$minor, sep = "."))
    }

    m_load_corpus <- function(p) {
      load_file(p$file)
      types <- unlist(p$types)
      if (is.null(types)) types <- character(0)
      cs <- p$cases
      if (!is.list(cs)) cs <- as.list(cs)
      assign(p$id, lapply(cs, as_args, types = types), envir = corpora)
      list(cases = length(cs))
    }

    m_drop <- function(p) {
      if (exists(p$id, envir = corpora, inherits = FALSE)) rm(list = p$id, envir = corpora)
      if (exists(p$id, envir = cases, inherits = FALSE)) rm(list = p$id, envir = cases)
      structure(list(), names = character(0))
    }

    m_execute <- function(p, item) {
      im <- impl_fn(p$name, p$file, p$impl)
      cs <- get(p$id, envir = corpora)
      start <- if (is.null(p$start)) 0L else as.integer(p$start)
      for (i in seq_along(cs)) {
        if (i <= start) next
        before <- if (is.null(im$stats)) 0 else im$stats()[2L]
        rec <- run_one(caller(im$f, cs[[i]]))
        if (!is.null(im$stats)) rec$fallback <- im$stats()[2L] > before
        item(rec)
      }
      structure(list(), names = character(0))
    }

    m_bench <- function(p) {
      im <- impl_fn(p$name, p$file, p$impl)
      cs <- get(p$id, envir = corpora)
      inner <- if (is.null(p$inner)) 1L else as.integer(p$inner)
      calls <- lapply(cs, function(a) caller(im$f, a))
      old <- options(warn = -1L)
      on.exit(options(old))
      ok <- vapply(calls, function(cl) tryCatch({
        eval(cl$call, cl$env)
        TRUE
      }, error = function(e) FALSE), TRUE)
      calls <- calls[ok]
      gc(FALSE)
      t0 <- unclass(Sys.time())
      for (r in seq_len(inner)) for (cl in calls) eval(cl$call, cl$env)
      list(ns = max(1, round((unclass(Sys.time()) - t0) * 1e9)))
    }

    # -------------------------------------------------------------- replay
    m_load_cases <- function(p) {
      cs <- p$cases
      if (!is.list(cs)) cs <- as.list(cs)
      assign(p$id, cs, envir = cases)
      list(cases = length(cs))
    }

    m_run_cases <- function(p, item) {
      fn <- p$name
      load_file(p$file)
      types <- unlist(p$types)
      if (is.null(types)) types <- character(0)
      cs <- get(p$id, envir = cases)
      kind <- if (is.null(p$impl$kind)) "current" else p$impl$kind
      f <- if (kind == "current") {
        lookup(fn)
      } else if (kind == "source") {
        orig <- lookup(fn)
        # a variant lives where the original was defined (not in a port's wrapper)
        inner <- get0(fn, envir = environment(orig), inherits = FALSE)
        if (is.function(inner) && identical(parent.env(environment(orig)), baseenv())) orig <- inner
        e <- new.env(parent = environment(orig))
        quiet(eval(parse(text = p$impl$source, keep.source = FALSE), envir = e))
        get(fn, envir = e, mode = "function")
      } else {
        stop("unknown replay implementation ", kind)
      }
      start <- if (is.null(p$start)) 0L else as.integer(p$start)
      end <- min(if (is.null(p$end)) length(cs) else as.integer(p$end), length(cs))
      for (i in seq_len(end)) {
        if (i <= start) next
        args <- tryCatch(as_args(cs[[i]], types), error = function(e) NULL)
        if (is.null(args)) {
          item(list(ret = NULL, mut = list(), error = "BFA:NotReplayable", fallback = FALSE))
          next
        }
        item(run_one(caller(f, args)))
      }
      st <- m_native_status(NULL)$kernels
      id <- p$`function`
      list(native = if (is.null(st[[id]])) NULL else st[[id]])
    }

    m_native_status <- function(p) {
      if (!file.exists(file.path(root, "bfa_native", "bfa_native.R"))) {
        return(list(present = FALSE, kernels = structure(list(), names = character(0))))
      }
      rt <- getOption("bfa.native")
      if (!is.environment(rt)) {
        return(list(present = TRUE, imported = FALSE, kernels = structure(list(), names = character(0))))
      }
      st <- rt$status_of()
      if (!length(st)) st <- structure(list(), names = character(0))
      list(present = TRUE, imported = TRUE, kernels = st)
    }

    # ----------------------------------------------------------- workloads
    # `Rscript [options] script.R args...`: the script runs in this process,
    # in the global environment, with its output discarded.
    workload <- function(run) {
      run <- unlist(run)
      if (!length(run) || !grepl("^Rscript(\\.exe)?$", basename(run[1L]))) {
        stop("workload is not `Rscript script.R ...`: ", paste(run, collapse = " "))
      }
      rest <- run[-1L]
      while (length(rest) && startsWith(rest[1L], "-")) {
        if (!rest[1L] %in% c("--vanilla", "--no-save", "--no-restore", "--no-environ", "--no-site-file",
                             "--no-init-file", "--quiet", "--slave", "--silent", "--no-echo") &&
            !startsWith(rest[1L], "--default-packages=")) {
          stop("Rscript option ", rest[1L], " is not supported in a workload run in process")
        }
        rest <- rest[-1L]
      }
      if (!length(rest)) stop("no script in ", paste(run, collapse = " "))
      normalizePath(file.path(root, rest[1L]), mustWork = TRUE)
    }

    run_workload <- function(run) {
      script <- workload(run)
      g <- globalenv()
      quitter <- function(save = "default", status = 0, runLast = TRUE) {
        stop(structure(class = c("bfa_quit", "error", "condition"),
                       list(message = "quit", call = NULL, status = status)))
      }
      had <- intersect(c("q", "quit"), ls(g, all.names = TRUE))
      if (length(had)) stop("the workload defines q or quit; it cannot run in process")
      assign("quit", quitter, envir = g)
      assign("q", quitter, envir = g)
      sink(nullfile())
      on.exit({
        sink()
        rm(list = c("q", "quit"), envir = g)
      })
      tryCatch(sys.source(script, envir = g, keep.source = FALSE), bfa_quit = function(c) {
        if (!isTRUE(c$status == 0)) stop("workload exited with status ", c$status)
      })
      script
    }

    m_profile <- function(p) {
      tf <- tempfile("bfa-rprof-")
      on.exit(unlink(tf))
      t0 <- proc.time()[[3L]]
      suppressWarnings(utils::Rprof(tf, interval = 0.005))  # clamped to what the platform allows
      done <- FALSE
      tryCatch({
        run_workload(p$run)
        done <- TRUE
      }, finally = utils::Rprof(NULL))
      wall <- proc.time()[[3L]] - t0
      lines <- readLines(tf)
      head <- lines[1L]
      interval <- as.numeric(sub(".*sample\\.interval=([0-9]+).*", "\\1", head)) / 1e6
      if (is.na(interval)) interval <- 0.02
      samples <- lines[-1L]
      samples <- samples[!startsWith(samples, "#")]
      want <- unlist(p$names)
      self <- new.env(parent = emptyenv())
      total <- new.env(parent = emptyenv())
      callers <- new.env(parent = emptyenv())
      bump <- function(env, k) assign(k, get0(k, envir = env, inherits = FALSE, ifnotfound = 0) + 1, envir = env)
      for (s in samples) {
        frames <- gsub('"', "", regmatches(s, gregexpr('"[^"]*"', s))[[1L]], fixed = TRUE)
        ours <- frames[frames %in% want]
        if (!length(ours)) next
        bump(self, ours[1L])
        for (f in unique(ours)) bump(total, f)
        if (length(ours) > 1L) {
          key <- ours[1L]
          prev <- get0(key, envir = callers, inherits = FALSE, ifnotfound = character(0))
          assign(key, unique(c(prev, ours[2L])), envir = callers)
        }
      }
      n <- max(1, length(samples))
      fs <- lapply(ls(total), function(k) {
        list(name = k, self = get0(k, envir = self, inherits = FALSE, ifnotfound = 0) * interval,
             total = get(k, envir = total) * interval,
             self_frac = get0(k, envir = self, inherits = FALSE, ifnotfound = 0) / n,
             cum_frac = get(k, envir = total) / n,
             callers = as.list(get0(k, envir = callers, inherits = FALSE, ifnotfound = character(0))))
      })
      list(wall_s = wall, profiled_s = length(samples) * interval, functions = fs)
    }

    # Arguments of real calls, read at entry, reservoir-sampled per function.
    # A private generator keeps the workload's own random stream untouched.
    m_capture <- function(p) {
      fns <- unlist(p$functions)
      limit <- if (is.null(p$limit)) 160L else as.integer(p$limit)
      max_elems <- if (is.null(p$max_elems)) 65536 else as.numeric(p$max_elems)
      seed <- if (is.null(p$seed)) 1 else (as.numeric(p$seed) %% 2147483646) + 1
      st <- new.env(parent = emptyenv())
      for (f in fns) {
        s <- new.env(parent = emptyenv())
        s$samples <- vector("list", limit)
        s$kept <- 0L
        s$seen <- 0
        s$skipped <- 0
        s$distinct <- new.env(parent = emptyenv())
        assign(f, s, envir = st)
      }
      rnd <- function(k) {   # uniform in 0..k-1 (Park-Miller)
        seed <<- (seed * 48271) %% 2147483647
        floor(seed / 2147483647 * k)
      }
      size_of <- function(v) if (is.list(v)) sum(vapply(v, size_of, 0)) + 1 else length(v)
      # A short fingerprint of a call's arguments for the distinct count: a
      # sketch (type, length, a few elements, two weighted sums), not their encoding.
      hx <- function(v) paste(sprintf("%a", v), collapse = ",")
      sig1 <- function(a) {
        if (is.null(a)) return("N")
        if (is.list(a)) return(paste0("L(", paste(vapply(a, sig1, ""), collapse = ";"), ")"))
        if (is.raw(a)) a <- as.integer(a)
        if (is.numeric(a) || is.logical(a)) {
          n <- length(a)
          v <- as.double(a)
          if (n <= 4L) return(paste0(typeof(a), ":", hx(v)))
          return(paste0(typeof(a), n, ":", hx(c(v[1L], v[n], sum(v), sum(v * (seq_len(n) %% 7L + 1L))))))
        }
        if (is.character(a)) return(paste0("S", length(a), ":", paste(utils::head(a, 4L), collapse = "\001")))
        paste0("?", typeof(a), length(a))
      }
      record <- function(f, args) {
        s <- get(f, envir = st)
        if (sum(vapply(args, size_of, 0)) > max_elems) {
          s$skipped <- s$skipped + 1
          return(invisible())
        }
        s$seen <- s$seen + 1
        if (length(s$distinct) < 100000L) {
          assign(paste(vapply(args, sig1, ""), collapse = "|"), TRUE, envir = s$distinct)
        }
        # Only a call that takes a reservoir slot is encoded.
        slot <- if (s$kept < limit) s$kept + 1L else rnd(s$seen) + 1
        if (slot > limit) return(invisible())
        e <- vapply(args, jval, "")
        if (any(grepl("\"r\":", e, fixed = TRUE))) {
          s$skipped <- s$skipped + 1
          return(invisible())
        }
        if (slot > s$kept) s$kept <- s$kept + 1L
        s$samples[[slot]] <- J(paste0("[", paste(e, collapse = ","), "]"))
      }
      recorder <- function(f, fun) {
        if (!is.function(fun) || is.primitive(fun)) return(fun)
        params <- names(formals(fun))
        if ("..." %in% params) return(fun)
        e <- new.env(parent = baseenv())
        assign("orig", fun, envir = e)
        assign("record", record, envir = e)
        syms <- lapply(params, as.name)
        body <- bquote({
          record(.(f), .(as.call(c(list(as.name("list")), syms))))
          .(as.call(c(list(as.name("orig")), syms)))
        })
        w <- function() NULL
        formals(w) <- formals(fun)
        body(w) <- body
        environment(w) <- e
        w
      }
      g <- globalenv()
      slots <- new.env(parent = emptyenv())
      for (f in fns) {
        local({
          name <- f
          cur <- get0(name, envir = g, inherits = FALSE)
          assign(name, cur, envir = slots)
          if (exists(name, envir = g, inherits = FALSE)) rm(list = name, envir = g)
          makeActiveBinding(name, function(v) {
            if (missing(v)) return(recorder(name, get(name, envir = slots)))
            assign(name, v, envir = slots)
          }, g)
        })
      }
      on.exit({
        for (f in fns) {
          if (exists(f, envir = g, inherits = FALSE)) rm(list = f, envir = g)
          v <- get0(f, envir = slots, inherits = FALSE)
          if (!is.null(v)) assign(f, v, envir = g)
        }
      })
      run_workload(p$run)
      out <- lapply(fns, function(f) get(f, envir = st))
      names(out) <- fns
      list(samples = lapply(out, function(s) s$samples[seq_len(s$kept)]),
           calls = lapply(out, function(s) s$seen),
           skipped = lapply(out, function(s) s$skipped),
           distinct = lapply(out, function(s) length(s$distinct)))
    }

    # --------------------------------------------------------------- serve
    root <- normalizePath(getwd())
    serve <- function() {
      fds <- strsplit(Sys.getenv("BFA_RUNNER_FDS"), ",", fixed = TRUE)[[1L]]
      inp <- file(paste0("/dev/fd/", fds[1L]), open = "r", raw = TRUE)
      out <- file(paste0("/dev/fd/", fds[2L]), open = "w", raw = TRUE)
      write <- function(msg) {
        writeLines(jplain(msg), out, useBytes = TRUE)
        flush(out)
      }
      repeat {
        line <- readLines(inp, n = 1L, warn = FALSE, encoding = "UTF-8")
        if (!length(line)) break
        req <- tryCatch(jparse(line), error = function(e) NULL)
        if (is.null(req)) next
        rid <- req$id
        fn <- get0(paste0("m_", req$method), envir = B, mode = "function", inherits = FALSE)
        res <- tryCatch({
          if (is.null(fn)) stop("unknown method ", req$method)
          params <- if (is.null(req$params)) list() else req$params
          r <- if (length(formals(fn)) == 2L) fn(params, function(it) write(list(id = rid, item = it))) else fn(params)
          list(id = rid, result = r)
        }, error = function(e) list(id = rid, error = paste0(class(e)[1L], ": ", conditionMessage(e))))
        write(res)
      }
    }
  })
  B$serve()
})
