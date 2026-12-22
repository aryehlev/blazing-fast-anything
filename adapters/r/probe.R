# What BFA puts into a workload's own R process: the profiler, or a recorder of the arguments of some functions.
#
# R reads this file where it reads the user's start-up file (R_PROFILE_USER), so the workload runs as its user starts
# it: at the top level, with its own arguments and options. The user's start-up file is read from here. BFA_R_PROBE is a
# folder with the file `plan`; what a process measures goes into files of its own there, because a workload can start R more
# than once. bfa_adapter.py writes the plan and reads the results.

invisible(local({
  dir <- Sys.getenv("BFA_R_PROBE")
  if (!nzchar(dir)) return(NULL)
  P <- new.env(parent = baseenv())
  sys.source(file.path(dirname(Sys.getenv("R_PROFILE_USER")), "json.R"), envir = P, keep.source = FALSE)
  P$dir <- dir
  P$plan <- P$jparse(readLines(file.path(dir, "plan"), encoding = "UTF-8", warn = FALSE))

  # The workload, and the processes that it starts, see the environment of its user.
  Sys.unsetenv("BFA_R_PROBE")
  own <- P$plan$user_profile
  if (is.null(own)) Sys.unsetenv("R_PROFILE_USER") else Sys.setenv(R_PROFILE_USER = own)
  if (isTRUE(P$plan$read_user_profile)) {
    init <- if (is.null(own)) c(".Rprofile", file.path(Sys.getenv("HOME"), ".Rprofile")) else path.expand(own[nzchar(own)])
    init <- init[file.exists(init)]
    if (length(init)) sys.source(init[1L], envir = globalenv(), keep.source = FALSE)
  }

  evalq(envir = P, {
    g <- globalenv()
    result <- function(kind) file.path(dir, paste0(kind, "-", Sys.getpid()))
    # The global environment is there until the end, so its finalizer runs when R ends, by `quit()` too.
    at_exit <- function(f) reg.finalizer(g, function(e) f(), onexit = TRUE)

    # --------------------------------------------------------- profile
    # Samples of the stack with the line each function is at: a function that `lapply()` calls is "FUN" by name.
    profile <- function() {
      options(keep.source = TRUE, keep.source.pkgs = TRUE)
      suppressWarnings(utils::Rprof(result("profile"), interval = 0.005, line.profiling = TRUE))  # R takes at least 10 ms
      at_exit(function() utils::Rprof(NULL))
      # Lines in the script that R was started with count from the start of each top-level expression, and have no file:
      # each function gets a file name of its own.
      mains <- unlist(plan$main)
      addTaskCallback(function(expr, value, ok, visible) {
        for (n in mains) {
          f <- get0(n, envir = g, mode = "function", inherits = FALSE)
          src <- attr(attr(f, "srcref"), "srcfile")
          if (is.environment(src) && !isTRUE(src$isFile)) src$filename <- paste0("bfa-main:", n)
        }
        TRUE
      })
    }

    # --------------------------------------------------------- capture
    # Arguments of real calls, read when the function is entered, with a sample of the calls kept for each function.
    # The functions are replaced where the program defines them, by an active binding in the global environment.
    limit <- if (is.null(plan$limit)) 160L else as.integer(plan$limit)
    max_elems <- if (is.null(plan$max_elems)) 65536 else as.numeric(plan$max_elems)
    seed <- if (is.null(plan$seed)) 1 else (as.numeric(plan$seed) %% 2147483646) + 1
    LOOK <- 20000      # calls that are all looked at; later ones only when they get a place in the sample

    rnd <- function(k) {   # uniform in 0..k-1 (Park-Miller): the program's own random numbers stay as they are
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
    fingerprint <- function(args) {
      s <- paste0("(", paste(vapply(args, sig1, ""), collapse = "|"))
      n <- nchar(s)
      if (n > 2000L) paste0(n, substr(s, 1L, 1000L), substr(s, n - 999L, n)) else s      # R's names have a limit
    }

    tally <- function() {
      s <- new.env(parent = emptyenv())
      s$samples <- vector("list", limit)
      s$kept <- 0L
      s$seen <- 0
      s$skipped <- 0
      s$distinct <- new.env(parent = emptyenv())
      s
    }

    record <- function(s, params, frame) {
      s$seen <- s$seen + 1
      slot <- if (s$kept < limit) s$kept + 1L else rnd(s$seen) + 1
      if (slot > limit && s$seen > LOOK) return(NULL)
      # An argument that is missing, or whose expression stops with an error, stays so for the function.
      kept <- tryCatch({
        args <- lapply(params, get, envir = frame, inherits = FALSE)
        if (sum(vapply(args, size_of, 0)) > max_elems) stop("too large")
        if (s$seen <= LOOK) assign(fingerprint(args), TRUE, envir = s$distinct)
        if (slot <= limit) {        # only a call that gets a place is encoded
          e <- vapply(args, jval, "")
          if (any(grepl("\"r\":", e, fixed = TRUE))) stop("not a value that can be written down")
          s$samples[[slot]] <- J(paste0("[", paste(e, collapse = ","), "]"))
          s$kept <- max(s$kept, slot)
        }
        TRUE
      }, error = function(e) FALSE)
      if (!kept) s$skipped <- s$skipped + 1
      NULL
    }

    # The function itself, with a call at the start of its body: what it finds with missing(), substitute(),
    # sys.call() or parent.frame() is what it found before.
    recorder <- function(f, s) {
      if (typeof(f) != "closure") return(f)
      params <- names(formals(f))
      if ("..." %in% params) return(f)
      note <- function() record(s, params, parent.frame())
      w <- as.function(c(formals(f), list(as.call(list(get("{", baseenv()), as.call(list(note)), body(f))))),
                       envir = environment(f))
      attributes(w) <- attributes(f)
      w
    }

    capture <- function() {
      fns <- unlist(plan$functions)
      tallies <- lapply(fns, function(f) tally())
      names(tallies) <- fns
      kept <- new.env(parent = emptyenv())
      bind <- function(early) {
        for (n in fns) {
          there <- exists(n, envir = g, inherits = FALSE)
          if (if (there) bindingIsActive(n, g) else !early) next
          local({
            name <- n
            set <- function(v) assign(name, list(v = v, w = recorder(v, tallies[[name]])), envir = kept)
            set(if (there) get(name, envir = g, inherits = FALSE))
            if (there) rm(list = name, envir = g)
            makeActiveBinding(name, function(v) if (missing(v)) get(name, envir = kept)$w else set(v), g)
          })
        }
        TRUE
      }
      # Before they are defined, because a script can define and call them in one expression; and after each expression
      # at the top level, because scripts start with `rm(list = ls())`.
      early <- isTRUE(plan$early)
      bind(early)
      addTaskCallback(function(expr, value, ok, visible) bind(early))
      at_exit(function() {
        out <- list(samples = lapply(tallies, function(s) s$samples[seq_len(s$kept)]),
                    calls = lapply(tallies, function(s) s$seen),
                    skipped = lapply(tallies, function(s) s$skipped),
                    distinct = lapply(tallies, function(s) length(s$distinct)))
        con <- file(result("capture"), open = "w", encoding = "")
        writeLines(jplain(out), con, useBytes = TRUE)
        close(con)
      })
    }

    switch(plan$what, profile = profile(), capture = capture())
  })
  NULL
}))
