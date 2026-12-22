# The JSON that BFA's R code reads and writes, in base R only (no jsonlite), with every value exact.
#
# Doubles cross as their IEEE bit patterns ({"f": "<16 hex digits>"}), read and written with readBin/writeBin; arrays of
# doubles or integers are decoded in one vectorised pass. R integers are 32-bit: a JSON number that does not fit becomes
# a double, and -2147483648 is NA_integer_ (the same bits), so NA round-trips.
#
# runner.R and probe.R load this into an environment whose parent is the base environment.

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
