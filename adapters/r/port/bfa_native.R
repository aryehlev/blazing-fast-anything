# Native kernels for this project, generated and verified by BlazinglyFastAnything.
#
# Each kernel in kernels.json replaces one R function, assigned at the top
# level of a file. The kernel is the verified assembly in
# kernels/<symbol>/kernel.s; the boundary glue (glue.s, also assembly) is a
# set of .Call routines that use only R's C API. They check the arguments'
# types exactly and, for any input the kernel does not handle (or when a base
# function the original calls has been masked), give NULL, and the wrapper
# installed here calls the original function. Behaviour is unchanged; only
# speed differs.
#
#     Rscript bfa_native/build.R     # assemble and link (clang, cc or gcc as driver)
#     BFA_DISABLE=1                  # run the original R everywhere
#
# A kernel runs only on the platform it was verified for, and only if this
# CPU has every instruction-set extension its assembly may use (kernels.json
# `target`). Otherwise, or if a kernel is not built or fails to load, or the
# function is no longer the verified definition, the function stays R.
#
# The hook at the end of each ported file sources this file into its own
# environment (kept in options("bfa.native")) and calls install(). A ported
# function that is sent to a worker process does so there. This file
# reads _build/kernels.R (written by build.R, used only while kernels.json is
# what it was built from) and parses no JSON. CPU extensions come from
# /proc/cpuinfo on Linux and from `sysctl` on macOS.
#
# All of this is part of the program's start, so R's just-in-time compiler is
# off while kernels are installed: it is written in R, and takes longer to
# compile these functions than they take to run.

DARWIN_X86 <- c(pni = "SSE3", ssse3 = "SSSE3", sse4_1 = "SSE4.1", sse4_2 = "SSE4.2", popcnt = "POPCNT",
                cx16 = "CX16", lahf_lm = "LAHF", movbe = "MOVBE", avx = "AVX1.0", avx2 = "AVX2", fma = "FMA",
                f16c = "F16C", bmi1 = "BMI1", bmi2 = "BMI2", abm = "LZCNT", avx512f = "AVX512F",
                avx512dq = "AVX512DQ", avx512bw = "AVX512BW", avx512vl = "AVX512VL", avx512cd = "AVX512CD",
                avx512ifma = "AVX512IFMA", avx512vbmi = "AVX512VBMI", aes = "AES", pclmulqdq = "PCLMULQDQ",
                sha_ni = "SHA", adx = "ADX", rdrand = "RDRAND", rdseed = "RDSEED", `3dnowprefetch` = "PREFETCHW")
DARWIN_ARM <- c(asimddp = "arm.FEAT_DotProd", asimdhp = "arm.FEAT_FP16", fphp = "arm.FEAT_FP16",
                i8mm = "arm.FEAT_I8MM", bf16 = "arm.FEAT_BF16", asimdrdm = "arm.FEAT_RDM", crc32 = "arm.FEAT_CRC32",
                atomics = "arm.FEAT_LSE", aes = "arm.FEAT_AES", pmull = "arm.FEAT_PMULL", sha1 = "arm.FEAT_SHA1",
                sha2 = "arm.FEAT_SHA256", lrcpc = "arm.FEAT_LRCPC", sha3 = "arm.FEAT_SHA3",
                sha512 = "arm.FEAT_SHA512", jscvt = "arm.FEAT_JSCVT", fcma = "arm.FEAT_FCMA",
                frint = "arm.FEAT_FRINTTS", sve = "arm.FEAT_SVE", sve2 = "arm.FEAT_SVE2")
DEPARSE <- c("keepInteger", "hexNumeric", "keepNA")

status <- list()
calls <- new.env(parent = emptyenv())
glues <- list()
originals <- list()
cpu <- NULL
built <- NULL

here_arch <- function() {
  a <- tolower(R.version$arch)
  if (a %in% c("x86_64", "amd64", "x64")) "x86_64" else if (a %in% c("aarch64", "arm64")) "aarch64" else a
}

here_os <- function() {
  s <- Sys.info()[["sysname"]]
  if (identical(s, "Darwin")) "macos" else if (identical(s, "Linux")) "linux" else tolower(s)
}

sysctl <- function(name) {
  out <- tryCatch(suppressWarnings(system2("/usr/sbin/sysctl", c("-n", name), stdout = TRUE, stderr = FALSE)),
                  error = function(e) character(0))
  if (!is.null(attr(out, "status"))) character(0) else out
}

# The extensions this CPU has, under /proc/cpuinfo's names.
cpu_features <- function() {
  if (here_os() == "linux") {
    lines <- tryCatch(readLines("/proc/cpuinfo", warn = FALSE), error = function(e) character(0))
    flags <- grep("^(flags|Features)\\s*:", lines, value = TRUE)[1L]
    if (is.na(flags)) return(character(0))
    return(strsplit(trimws(sub("^[^:]*:", "", flags)), "\\s+")[[1L]])
  }
  if (here_os() == "macos") {
    if (here_arch() == "x86_64") {
      words <- toupper(unlist(strsplit(c(sysctl("machdep.cpu.features"), sysctl("machdep.cpu.leaf7_features"),
                                         sysctl("machdep.cpu.extfeatures")), "\\s+")))
      return(names(DARWIN_X86)[DARWIN_X86 %in% words])
    }
    have <- vapply(DARWIN_ARM, function(n) identical(sysctl(paste0("hw.optional.", n)), "1"), TRUE)
    return(unique(names(DARWIN_ARM)[have]))
  }
  character(0)
}

# What this machine lacks to run a kernel built for `target` (NULL: nothing).
lacking <- function(target) {
  if (!identical(target$arch, here_arch()) || !identical(target$os, here_os())) {
    return(paste0(target$arch, "/", target$os, " (this is ", here_arch(), "/", here_os(), ")"))
  }
  need <- unlist(target$features)
  if (!length(need)) return(NULL)
  if (is.null(cpu)) cpu <<- cpu_features()
  miss <- setdiff(need, cpu)
  if (length(miss)) miss else NULL
}

manifest <- function() {
  if (!is.null(built)) return(built)
  dir <- file.path(root, "bfa_native")
  bytes <- function(path) tryCatch(suppressWarnings(readBin(path, "raw", file.size(path))), error = function(e) NULL)
  json <- bytes(file.path(dir, "kernels.json"))
  if (!length(json) || !identical(json, bytes(file.path(dir, "_build", "kernels.json")))) return(list())  # not built, or changed since
  b <- tryCatch(dget(file.path(dir, "_build", "kernels.R")), error = function(e) NULL)
  if (!is.list(b)) return(list())
  built <<- b
  built
}

# What a wrapper finds its kernel by, in `calls`: the function's name and its verified definition. An address is
# no use to it: a wrapper may be sent to another process, or saved in a workspace or a package, and called there.
token_of <- function(k) paste(c(k$`function`, k$def), collapse = "\n")

# The first call in a process that has not loaded the port in the folder `root`: loads it, and gives the address of
# the kernel `token` stands for, or FALSE (the original runs). It goes where the wrappers go, so it uses nothing
# else of this file. A package remembers the folder it was installed from, which may be one in /tmp that is long
# gone: nothing is loaded from where anyone but this user and root could have put it.
load_port <- function(root, token) {
  key <- paste0("bfa.native:", root)
  rt <- getOption(key)
  if (is.null(rt)) {
    rt <- list(calls = new.env(parent = emptyenv()))
    tryCatch({
      dir <- at <- file.path(root, "bfa_native", "_build")
      me <- file.info(tempdir())$uid
      repeat {
        i <- file.info(at)
        mode <- as.integer(i$mode)  # 2: anyone may write there; 512 (sticky): but not replace what is another's
        if (!isTRUE(i$uid %in% c(0L, me)) || bitwAnd(mode, 514L) == 2L || normalizePath(dir) != dir) break
        if (dirname(at) == at) {
          port <- new.env(parent = baseenv())
          port$root <- root
          if (Sys.getenv("BFA_DISABLE") != "1") {
            sys.source(file.path(root, "bfa_native", "bfa_native.R"), envir = port, keep.source = FALSE)
            rt <- port
          }
          break
        }
        at <- dirname(at)
      }
    }, error = function(e) NULL)
    options(structure(list(rt), names = key))
    if (is.environment(rt)) options(bfa.native = getOption("bfa.native", rt))
  }
  call <- if (is.environment(rt)) tryCatch(rt$load_again(token), error = function(e) NULL)
  if (is.null(call)) call <- FALSE
  assign(token, call, envir = rt$calls)
  call
}

# An R wrapper with the original's formals: the kernel through the glue,
# the original whenever the glue gives NULL. The glue forces the arguments.
wrapper <- function(name, orig, token) {
  e <- new.env(parent = baseenv())
  assign(name, orig, envir = e)
  e$.bfa_load <- load_port
  environment(e$.bfa_load) <- baseenv()
  syms <- lapply(names(formals(orig)), as.name)
  fallback <- as.call(c(list(as.name(name)), syms))
  miss <- Reduce(function(a, b) call("||", a, b), lapply(syms, function(s) call("missing", s)))
  body <- bquote({
    if (.(miss)) return(.(fallback))
    .bfa <- getOption(.(paste0("bfa.native:", root)))$calls[[.(token)]]
    if (is.null(.bfa)) .bfa <- .bfa_load(.(root), .(token))
    if (is.logical(.bfa)) return(.(fallback))
    .bfa <- .Call(.bfa, environment(), .(environment(orig)))
    if (is.null(.bfa)) .(fallback) else .bfa
  })
  w <- function() NULL
  formals(w) <- formals(orig)
  body(w) <- body
  environment(w) <- e
  w
}

# The address that runs the kernel `k` in this process; NULL, and why in `status`, if there is none.
load_one <- function(k) {
  fn <- k$`function`
  miss <- lacking(k$target)
  if (!is.null(miss)) {
    status[[fn]] <<- list(state = "unsupported-cpu", missing = as.list(miss))
    return(NULL)
  }
  lib <- file.path(root, "bfa_native", "_build", paste0(k$ext, ".so"))
  if (!file.exists(lib)) {
    status[[fn]] <<- list(state = "not built", ext = k$ext)
    return(NULL)
  }
  dll <- tryCatch(dyn.load(lib, local = TRUE, now = TRUE), error = function(e) e)
  if (inherits(dll, "error")) {
    status[[fn]] <<- list(state = paste("load failed:", conditionMessage(dll)), ext = k$ext)
    return(NULL)
  }
  addr <- function(n) getNativeSymbolInfo(n, dll)$address
  if (!tryCatch(isTRUE(.Call(addr("bfa_glue_bind"))), error = function(e) FALSE)) {
    status[[fn]] <<- list(state = "not bound", ext = k$ext)
    return(NULL)
  }
  glues[[fn]] <<- addr("bfa_glue_stats")
  status[[fn]] <<- list(state = "native", ext = k$ext)
  assign(token_of(k), addr("bfa_glue_call"), envir = calls)
}

install_one <- function(k, env) {
  fn <- k$`function`
  name <- k$qualname
  orig <- get0(name, envir = env, inherits = FALSE)
  if (!is.function(orig) || is.primitive(orig)) {
    status[[fn]] <<- list(state = "missing")
    return(invisible())
  }
  def <- tryCatch(eval(str2lang(paste(k$def, collapse = "\n")), baseenv()), error = function(e) NULL)
  # keep.source = TRUE (interactive R) leaves srcref attributes in the body
  plain <- tryCatch(utils::removeSource(orig), error = function(e) orig)
  if (is.null(def) || !identical(plain, def, ignore.environment = TRUE)) {
    status[[fn]] <<- list(state = "changed: not the verified definition")
    return(invisible())
  }
  if (is.null(load_one(k))) return(invisible())
  assign(name, wrapper(name, orig, token_of(k)), envir = env)
  originals[[fn]] <<- orig
  invisible()
}

# The value of `expr`, computed with the just-in-time compiler off (see the top of this file).
interpreted <- function(expr) {
  jit <- compiler::enableJIT(0L)
  on.exit(compiler::enableJIT(jit))
  expr
}

# The address for a wrapper that another process made, or NULL.
load_again <- function(token) interpreted({
  k <- Filter(function(k) identical(token_of(k), token), manifest())
  if (length(k)) load_one(k[[1L]])
})

# Called by the hook at the end of each ported file, with the environment
# the file is evaluated in.
install <- function(file, env) {
  if (identical(Sys.getenv("BFA_DISABLE"), "1") || .Platform$OS.type != "unix") return(invisible())
  interpreted(for (k in manifest()) {
    if (identical(k$file, file)) tryCatch(install_one(k, env), error = function(e) NULL)
  })
  invisible()
}

# Per function id (file.name, as in kernels.json): state ("native", "not built", ...) and, for native ones, the
# calls the wrapper made and how many ran the original.
status_of <- function() {
  out <- status
  for (fn in names(glues)) {
    s <- .Call(glues[[fn]])
    out[[fn]]$calls <- s[1L]
    out[[fn]]$fallbacks <- s[2L]
  }
  out
}

# The original R function a kernel replaced, by function id (NULL if none).
original <- function(fn) originals[[fn]]
