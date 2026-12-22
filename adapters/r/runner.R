# BFA runner for R: runs the project's code for BFA's R adapter
# (bfa_adapter.py). The protocol is in adapters/common/bfa_host.py: JSON lines
# on the file descriptors named by BFA_RUNNER_FDS; whatever user code prints
# goes to the adapter's stderr. The adapter enforces timeouts by killing this
# process, so nothing here interrupts user code.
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
    # Rscript writes a space in a path as "~+~".
    here <- gsub("~+~", " ", sub("^--file=", "", grep("^--file=", commandArgs(), value = TRUE)[1L]), fixed = TRUE)
    sys.source(file.path(dirname(here), "json.R"), envir = B, keep.source = FALSE)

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

    # Natives run through the port's own wrapper, so that what is measured is what a port runs.
    lab <- new.env(parent = baseenv())
    lab$root <- "the lab"
    sys.source(file.path(dirname(here), "port", "bfa_native.R"), envir = lab, keep.source = FALSE)
    options("bfa.native:the lab" = lab)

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
      ok <- .Call(sym("bfa_glue_bind"))
      if (!isTRUE(ok)) stop("the glue refused to bind ", fn)
      stats <- sym("bfa_glue_stats")
      assign(key, sym("bfa_glue_call"), envir = lab$calls)
      hit <- list(f = lab$wrapper(fn, orig, key), stats = function() .Call(stats))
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
      rt <- getOption(paste0("bfa.native:", normalizePath(root)))
      if (!is.environment(rt)) {
        return(list(present = TRUE, imported = FALSE, kernels = structure(list(), names = character(0))))
      }
      st <- rt$status_of()
      if (!length(st)) st <- structure(list(), names = character(0))
      list(present = TRUE, imported = TRUE, kernels = st)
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
