-- BFA runner for Lua 5.4: runs user code for the Lua adapter (bfa_adapter.py).
--
-- Speaks the runner protocol of adapters/common/bfa_host.py: JSON lines on
-- the two file descriptors named by BFA_RUNNER_FDS ("<in>,<out>"), so that
-- whatever user code prints cannot corrupt them. Values cross it exactly:
-- integers as numbers (or {"i": "<decimal>"} past 2^53), floats as
-- {"f": "<16 hex digits of the IEEE bits>"}, strings as {"b": "<hex>"},
-- sequences as arrays and other tables as {"d": [[k, v], ...]}.
--
-- A function is found from its target ({file, module, kind, path, line}):
-- a field of the table a module returns, or a global. The adapter sends it
-- with every request.

local EXACT = 1 << 53
local unpack = table.unpack

-- ------------------------------------------------------------------ JSON
local ARR = {}                       -- metatable marking a JSON array (field n: its length)
local NULL = setmetatable({}, {__name = "null"})

local function arr(t, n)
  t = t or {}
  t.n = n or #t
  return setmetatable(t, ARR)
end

local decode
do
  local esc = {['"'] = '"', ["\\"] = "\\", ["/"] = "/", b = "\b", f = "\f", n = "\n", r = "\r", t = "\t"}
  local function utf8char(c)
    return utf8.char(c)
  end
  local function skip(s, i)
    return (s:find("[^ \t\r\n]", i)) or #s + 1
  end
  local value
  local function str(s, i)            -- s:sub(i, i) == '"'
    local out, j = {}, i + 1
    while true do
      local a, b = s:find('["\\]', j)
      if not a then error("unterminated string") end
      out[#out + 1] = s:sub(j, a - 1)
      if s:sub(a, a) == '"' then return table.concat(out), a + 1 end
      local c = s:sub(a + 1, a + 1)
      if c == "u" then
        local cp = tonumber(s:sub(a + 2, a + 5), 16)
        local nx = a + 6
        if cp >= 0xD800 and cp < 0xDC00 and s:sub(nx, nx + 1) == "\\u" then
          local lo = tonumber(s:sub(nx + 2, nx + 5), 16)
          if lo >= 0xDC00 and lo < 0xE000 then
            cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00)
            nx = nx + 6
          end
        end
        out[#out + 1] = utf8char(cp)
        j = nx
      else
        out[#out + 1] = esc[c] or error("bad escape \\" .. c)
        j = a + 2
      end
    end
  end
  function value(s, i)
    i = skip(s, i)
    local c = s:sub(i, i)
    if c == "{" then
      local t = {}
      i = skip(s, i + 1)
      if s:sub(i, i) == "}" then return t, i + 1 end
      while true do
        local k
        k, i = str(s, skip(s, i))
        i = skip(s, i)
        if s:sub(i, i) ~= ":" then error("expected ':' at " .. i) end
        t[k], i = value(s, i + 1)
        i = skip(s, i)
        c = s:sub(i, i)
        if c == "}" then return t, i + 1 end
        if c ~= "," then error("expected ',' or '}' at " .. i) end
        i = i + 1
      end
    elseif c == "[" then
      local t, n = {}, 0
      i = skip(s, i + 1)
      if s:sub(i, i) == "]" then return arr(t, 0), i + 1 end
      while true do
        n = n + 1
        t[n], i = value(s, i)
        i = skip(s, i)
        c = s:sub(i, i)
        if c == "]" then return arr(t, n), i + 1 end
        if c ~= "," then error("expected ',' or ']' at " .. i) end
        i = i + 1
      end
    elseif c == '"' then
      return str(s, i)
    elseif s:sub(i, i + 3) == "true" then
      return true, i + 4
    elseif s:sub(i, i + 4) == "false" then
      return false, i + 5
    elseif s:sub(i, i + 3) == "null" then
      return NULL, i + 4
    else
      local num = s:match("^-?[%d.eE+-]+", i)
      local v = num and tonumber(num)
      if v == nil then error("unexpected '" .. c .. "' at " .. i) end
      return v, i + #num
    end
  end
  function decode(s)
    local v = value(s, 1)
    return v
  end
end

local encode
do
  local function quote(s)
    return '"' .. s:gsub('[%c"\\\128-\255]', function(c)
      local b = c:byte()
      if c == '"' then return '\\"' elseif c == "\\" then return "\\\\"
      elseif c == "\n" then return "\\n" elseif c == "\t" then return "\\t" end
      return string.format("\\u%04x", b)      -- control characters; other bytes as Latin-1
    end) .. '"'
  end
  function encode(v)
    local t = type(v)
    if v == NULL or v == nil then return "null"
    elseif t == "boolean" then return tostring(v)
    elseif t == "number" then
      if math.type(v) == "integer" then return string.format("%d", v) end
      if v ~= v or v == math.huge or v == -math.huge then return "null" end
      return string.format("%.17g", v)
    elseif t == "string" then return quote(v)
    elseif t == "table" then
      local out = {}
      local n = getmetatable(v) == ARR and v.n or nil
      if not n then                       -- a plain Lua sequence is an array too
        local count, max = 0, 0
        for k in pairs(v) do
          count = count + 1
          if math.type(k) == "integer" and k > max then max = k end
        end
        if count > 0 and count == max then n = max end
      end
      if n then
        for i = 1, n do out[i] = encode(v[i]) end
        return "[" .. table.concat(out, ",") .. "]"
      end
      local keys = {}
      for k in pairs(v) do keys[#keys + 1] = tostring(k) end
      table.sort(keys)
      for _, k in ipairs(keys) do out[#out + 1] = quote(k) .. ":" .. encode(v[k] == nil and v[tonumber(k)] or v[k]) end
      return "{" .. table.concat(out, ",") .. "}"
    end
    return quote(tostring(v))
  end
end

-- --------------------------------------------------------------- values
local function hex(s)
  return (s:gsub(".", function(c) return string.format("%02x", c:byte()) end))
end

local function unhex(h)
  return (h:gsub("%x%x", function(x) return string.char(tonumber(x, 16)) end))
end

local function dec(j)
  if j == NULL then return nil end
  local t = type(j)
  if t ~= "table" then return j end
  if getmetatable(j) == ARR then
    local out = {}
    for i = 1, j.n do out[i] = dec(j[i]) end
    return out
  end
  if j.f then return (string.unpack(">d", unhex(j.f))) end
  if j.i then return math.tointeger(tonumber(j.i)) or tonumber(j.i) end
  if j.b then return unhex(j.b) end
  if j.ba then
    local out, s = {}, unhex(j.ba)
    for i = 1, #s do out[i] = s:byte(i) end
    return out
  end
  if j.t then return dec(j.t) end
  if j.d then
    local out = {}
    for i = 1, j.d.n do
      local k = dec(j.d[i][1])
      if k ~= nil then out[k] = dec(j.d[i][2]) end
    end
    return out
  end
  error("cannot decode a value with keys " .. table.concat((function()
    local ks = {}
    for k in pairs(j) do ks[#ks + 1] = tostring(k) end
    return ks
  end)(), ","))
end

-- A table that is exactly a sequence 1..#t (raw), else nil.
local function seq_len(t)
  local n = rawlen(t)
  local count = 0
  for k in next, t do
    if math.type(k) ~= "integer" or k < 1 or k > n then return nil end
    count = count + 1
  end
  if count ~= n then return nil end
  return n
end

local function enc(v, depth)
  depth = depth or 0
  local t = type(v)
  if v == nil then return NULL end
  if t == "boolean" then return v end
  if t == "number" then
    if math.type(v) == "integer" then
      if v >= -EXACT and v <= EXACT then return v end
      return {i = string.format("%d", v)}
    end
    return {f = hex(string.pack(">d", v))}
  end
  if t == "string" then return {b = hex(v)} end
  if t == "table" and depth < 64 then
    local n = seq_len(v)
    if n then
      local out = {}
      for i = 1, n do out[i] = enc(rawget(v, i), depth + 1) end
      return arr(out, n)
    end
    local items = {}
    for k, x in next, v do items[#items + 1] = {encode(enc(k, depth + 1)), k, x} end
    table.sort(items, function(a, b) return a[1] < b[1] end)
    local d = {}
    for i, it in ipairs(items) do d[i] = arr({enc(it[2], depth + 1), enc(it[3], depth + 1)}, 2) end
    return {d = arr(d, #d)}
  end
  return {r = "<" .. t .. ">", ty = t}
end

local function replayable(e)
  if type(e) ~= "table" or e == NULL then return true end
  if e.r then return false end
  if getmetatable(e) == ARR then
    for i = 1, e.n do if not replayable(e[i]) then return false end end
    return true
  end
  if e.d then
    for i = 1, e.d.n do
      if not replayable(e.d[i][1]) or not replayable(e.d[i][2]) then return false end
    end
  end
  return true
end

local function size_of(v, limit)
  local t = type(v)
  if t == "string" then return 1 + #v // 8 end
  if t ~= "table" then return 1 end
  local s = 1
  for k, x in next, v do
    s = s + size_of(k, limit) + size_of(x, limit)
    if s > limit then return s end
  end
  return s
end

-- A key for the distinct-call count. Small arguments are keyed by their exact
-- encoding. Large ones are keyed by a sketch (length plus about 34 evenly
-- spaced elements), because encoding every argument of every call costs far
-- more than the workload when a hot function takes large arrays, and keeping
-- those encodings as keys held gigabytes. The count is a statistic: a sketch
-- can merge two calls that differ only in unsampled elements.
local function sketch(v, depth)
  local t = type(v)
  if t == "number" then
    return math.type(v) == "integer" and string.format("%d", v) or string.format("%a", v)
  end
  if t == "string" then
    if #v <= 64 then return #v .. ":" .. v end
    return #v .. ":" .. v:sub(1, 32) .. v:sub(-32)
  end
  if t ~= "table" then return t .. ":" .. tostring(v) end
  local n = rawlen(v)
  if depth >= 2 then return "{" .. n end
  local parts = {"{" .. n}
  for i = 1, n, math.max(1, n // 32) do parts[#parts + 1] = sketch(rawget(v, i), depth + 1) end
  if n > 0 then
    parts[#parts + 1] = sketch(rawget(v, n), depth + 1)
  else
    local m = 0
    for k, x in next, v do
      parts[#parts + 1] = sketch(k, depth + 1) .. "=" .. sketch(x, depth + 1)
      m = m + 1
      if m == 32 then break end
    end
  end
  return table.concat(parts, ",")
end

local function call_key(args, nparams)
  local size = 0
  for i = 1, nparams do size = size + size_of(args[i], 257) end
  if size <= 256 then
    local e = {}
    for i = 1, nparams do e[i] = enc(args[i]) end
    return encode(arr(e, nparams))
  end
  local parts = {}
  for i = 1, nparams do parts[i] = sketch(args[i], 0) end
  return "~" .. table.concat(parts, "|")
end

local function copy(v)
  if type(v) ~= "table" then return v end
  local out = {}
  for k, x in next, v do out[k] = copy(x) end
  return out
end

-- "kernels.lua:12: attempt to ..." -> "attempt to ...": where an error was
-- raised differs between a file and a variant loaded from a string.
local function error_name(e)
  if type(e) == "string" then
    return (e:gsub("^[^\n]-:%d+: ", "", 1))
  end
  return "error object (" .. type(e) .. ")"
end

-- ------------------------------------------------------------ the project
local root
local loaded_files = {}

local function abspath(p)
  if p:sub(1, 1) == "/" then return p end
  p = p:gsub("^%./", "")
  return root .. "/" .. p
end

local real_root = ...                  -- the root with symlinks resolved (macOS: /var -> /private/var)

local function relpath(source)
  -- a chunk's source ("@./kernels.lua", "@/abs/kernels.lua") -> path relative to root, or nil
  if type(source) ~= "string" or source:sub(1, 1) ~= "@" then return nil end
  local p = source:sub(2)
  if p:sub(1, 1) ~= "/" then p = root .. "/" .. p:gsub("^%./", "") end
  p = p:gsub("/%./", "/")
  for _, r in ipairs({root, real_root}) do
    if r and p:sub(1, #r + 1) == r .. "/" then return p:sub(#r + 2) end
  end
  return nil
end

local function load_module(target)
  if target.kind == "field" then
    local m = package.loaded[target.module]
    if m == nil then
      local path = abspath(target.file)
      local chunk = assert(loadfile(path))
      m = chunk(target.module, path)
      if m == nil then m = package.loaded[target.module] end
      package.loaded[target.module] = m == nil and true or m
    end
    return m
  end
  if not loaded_files[target.file] then
    local path = abspath(target.file)
    local chunk = assert(loadfile(path))
    chunk(target.file:gsub("%.lua$", ""):gsub("/", "."), path)
    loaded_files[target.file] = true
  end
  return _G
end

local function current(target)
  local t = load_module(target)
  local path = target.path
  for i = 1, #path do
    if type(t) ~= "table" then error("no function " .. table.concat(path, ".") .. " in " .. target.file) end
    t = t[path[i]]
  end
  if t == nil then error("no function " .. table.concat(path, ".") .. " in " .. target.file) end
  return t
end

-- The runtimes of the project's port: a hook names the project as the path of its file did.
local function runtimes()
  local out = {}
  for _, r in ipairs({"", root .. "/", real_root .. "/"}) do out[#out + 1] = package.loaded["bfa_native:" .. r] end
  return out
end

-- The original Lua function behind the current one (the port replaces it with a C closure).
local function original(fn_id, target)
  local f = current(target)
  if type(f) == "function" and debug.getinfo(f, "S").what ~= "Lua" then
    for _, bfa in ipairs(runtimes()) do f = bfa.original(fn_id) or f end
  end
  return f
end

-- A variant of the function's source ("return function(...) ... end"), with the
-- original's upvalues (module locals, _ENV) shared by name.
local function variant(orig, src, label)
  local names, idx = {}, {}
  local i = 1
  while true do
    local name = debug.getupvalue(orig, i)
    if name == nil then break end
    if name ~= "_ENV" and name:match("^[%a_][%w_]*$") then names[#names + 1] = name end
    idx[name] = i
    i = i + 1
  end
  local prefix = #names > 0 and ("local " .. table.concat(names, ", ") .. "; ") or ""
  local chunk, err = load(prefix .. src, "=" .. (label or "variant"), "t")
  if not chunk then error(err) end
  local fn = chunk()
  local k = 1
  while true do
    local name = debug.getupvalue(fn, k)
    if name == nil then break end
    if idx[name] then debug.upvaluejoin(fn, k, orig, idx[name]) end
    k = k + 1
  end
  return fn
end

-- ------------------------------------------------------------- execution
local corpora, cases_by_id, natives = {}, {}, {}

local function call_one(fn, args, nargs)
  local r = table.pack(pcall(fn, unpack(args, 1, nargs)))
  local rec = {ret = NULL, mut = arr({}, 0), error = NULL, fallback = false}
  if r[1] then
    if r.n == 2 then
      rec.ret = enc(r[2])
    elseif r.n > 2 then
      local t = {}
      for i = 2, r.n do t[i - 1] = enc(r[i]) end
      rec.ret = {t = arr(t, r.n - 1)}
    end
  else
    rec.error = error_name(r[2])
  end
  return rec
end

local function impl(p)
  local target = p.target
  local imp = p.impl
  -- the original Lua function, also where a ported module installed a kernel
  if imp.kind == "reference" then return original(p["function"], target), nil end
  if imp.kind ~= "native" then error("unknown implementation " .. tostring(imp.kind)) end
  local key = p["function"] .. "\0" .. imp.lib
  local hit = natives[key]
  if not hit then
    local loader, err = package.loadlib(imp.lib, "luaopen_" .. imp.ext)
    if not loader then error("cannot load " .. imp.lib .. ": " .. tostring(err)) end
    local glue = loader()
    hit = {glue.bind(original(p["function"], target)), glue.stats}
    natives[key] = hit
  end
  return hit[1], hit[2]
end

local M = {}

function M.hello()
  if _VERSION ~= "Lua 5.4" then
    error("BFA's Lua pack needs Lua 5.4 (PUC-Rio); this is " .. tostring(_VERSION) ..
          " (set BFA_LUA to a Lua 5.4 interpreter)")
  end
  return {runtime = "lua", version = _VERSION:gsub("^Lua ", ""), engine = "PUC-Rio"}
end

function M.load_corpus(p)
  local mut = {}
  for i = 1, p.types.n do
    if p.types[i]:sub(1, 4) == "mut_" then mut[#mut + 1] = i end
  end
  local cases = {}
  for i = 1, p.cases.n do
    local c = p.cases[i]
    local args = {}
    for k = 1, c.n do args[k] = dec(c[k]) end
    cases[i] = {args, c.n}
  end
  corpora[p.id] = {cases, mut}
  return {cases = #cases}
end

function M.drop(p)
  corpora[p.id] = nil
  cases_by_id[p.id] = nil
  return {}
end

function M.execute(p, item)
  local fn, stats = impl(p)
  local corpus = assert(corpora[p.id], "no corpus " .. tostring(p.id))
  local cases, mut = corpus[1], corpus[2]
  for i = (p.start or 0) + 1, #cases do
    local args, n = cases[i][1], cases[i][2]
    local call = {unpack(args, 1, n)}
    for _, k in ipairs(mut) do call[k] = copy(args[k]) end
    local before = stats and select(2, stats()) or 0
    local rec = call_one(fn, call, n)
    local m = {}
    for j, k in ipairs(mut) do m[j] = enc(call[k]) end
    rec.mut = arr(m, #mut)
    if stats then rec.fallback = select(2, stats()) > before end
    item(rec)
  end
  return {}
end

function M.bench(p)
  local fn = impl(p)
  local corpus = assert(corpora[p.id], "no corpus " .. tostring(p.id))
  local cases, mut = corpus[1], corpus[2]
  local inner = p.inner or 1
  local total = 0.0
  collectgarbage("collect")
  collectgarbage("stop")
  local ok, err = pcall(function()
    for _ = 1, inner do
      local calls = {}
      for i, c in ipairs(cases) do
        local a = {unpack(c[1], 1, c[2])}
        for _, k in ipairs(mut) do a[k] = copy(c[1][k]) end
        calls[i] = a
      end
      local t0 = os.clock()
      for i, c in ipairs(cases) do
        pcall(fn, unpack(calls[i], 1, c[2]))
      end
      total = total + (os.clock() - t0)
    end
  end)
  collectgarbage("restart")
  if not ok then error(err) end
  return {ns = math.floor(total * 1e9)}
end

function M.load_cases(p)
  local cases = {}
  for i = 1, p.cases.n do cases[i] = p.cases[i] end
  cases_by_id[p.id] = cases
  return {cases = #cases}
end

local function native_status()
  local f = io.open(root .. "/bfa_native/init.lua", "r")
  if not f then return {present = false, kernels = {}} end
  f:close()
  local kernels, all = {}, runtimes()
  for _, bfa in ipairs(all) do
    for fn, s in pairs(bfa.status()) do kernels[fn] = s end
  end
  return {present = true, imported = #all > 0, kernels = kernels}
end

function M.native_status()
  return native_status()
end

function M.run_cases(p, item)
  local fn_id, target = p["function"], p.target
  local imp = p.impl or {kind = "current"}
  local fn = current(target)
  if imp.kind == "source" then
    fn = variant(original(fn_id, target), imp.source, imp.label)
  elseif imp.kind ~= "current" then
    error("unknown replay implementation " .. tostring(imp.kind))
  end
  local cases = assert(cases_by_id[p.id], "no cases " .. tostring(p.id))
  local last = math.min(p["end"] or #cases, #cases)
  for i = (p.start or 0) + 1, last do
    local c = cases[i]
    local args = {}
    for k = 1, c.n do args[k] = dec(c[k]) end
    local rec = call_one(fn, args, c.n)
    local m = {}
    for k = 1, c.n do m[k] = enc(args[k]) end
    rec.mut = arr(m, c.n)
    item(rec)
  end
  local st = native_status().kernels[fn_id]
  return {native = st == nil and NULL or st}
end

-- ------------------------------------------------------------- workloads
local function workload(run)
  local argv = {}
  for i = 1, run.n do argv[i] = run[i] end
  local exe = table.remove(argv, 1)
  if not exe or not exe:match("lua[%d.]*$") then
    error("workload is not `lua script.lua ...`: " .. table.concat({exe or "", unpack(argv)}, " "))
  end
  local pre = {}
  while argv[1] and argv[1]:sub(1, 1) == "-" do
    local a = table.remove(argv, 1)
    if a == "--" then break
    elseif a == "-l" then pre[#pre + 1] = {"l", table.remove(argv, 1)}
    elseif a:sub(1, 2) == "-l" then pre[#pre + 1] = {"l", a:sub(3)}
    elseif a == "-e" then pre[#pre + 1] = {"e", table.remove(argv, 1)}
    elseif a == "-W" then -- warnings: nothing to do
    else error("lua option " .. a .. " is not supported in a workload run in process") end
  end
  local script = table.remove(argv, 1) or error("no script in the workload command")
  return abspath(script), argv, pre, exe
end

local EXIT = {}

local function run_workload(run)
  local script, args, pre, exe = workload(run)
  local saved = {print = print, exit = os.exit, arg = arg, out = io.output()}
  local null = io.open("/dev/null", "w")
  print = function() end
  os.exit = function(code)
    if code == nil or code == true or code == 0 then error(EXIT, 0) end
    error({exit = code}, 0)
  end
  io.output(null)
  local a = {[-1] = exe, [0] = script}
  for i, v in ipairs(args) do a[i] = v end
  arg = a
  local ok, err = pcall(function()
    for _, x in ipairs(pre) do
      if x[1] == "l" then
        local name, mod = x[2]:match("^([^=]+)=(.+)$")
        if name then _G[name] = require(mod) else _G[x[2]] = require(x[2]) end
      else
        assert(load(x[2], "=(command line)"))()
      end
    end
    local chunk = assert(loadfile(script))
    chunk(unpack(args))
  end)
  print, os.exit, arg = saved.print, saved.exit, saved.arg
  io.output(saved.out)
  null:close()
  if not ok and err ~= EXIT then
    if type(err) == "table" and err.exit ~= nil then
      error("workload exited with status " .. tostring(err.exit), 0)
    end
    error(err, 0)
  end
  return script
end

local function portable(path, entry)
  if path == nil then return false end
  local base = path:match("[^/]+$") or path
  return abspath(path) ~= entry and not base:match("^test_") and not base:match("_test%.lua$")
    and not base:match("_spec%.lua$") and not path:match("^tests?/") and not path:match("^spec/")
end

-- Wrap the target functions of the modules the workload requires (and of
-- those already loaded): `on_call(id, ...)` sees every call. Returns a function
-- that puts the originals back.
local function wrap_targets(targets, on_call)
  local by_module, wrapped = {}, {}
  for id, t in pairs(targets) do
    if t.kind == "field" then
      by_module[t.module] = by_module[t.module] or {}
      by_module[t.module][id] = t
    end
  end
  local function wrap_module(name, mod)
    local list = by_module[name]
    if not list and type(name) == "string" then
      -- the same file required under another name ("src.kernels" and "kernels")
      local path = package.searchpath(name, package.path)
      local rel = path and relpath("@" .. path)
      if rel then
        for _, group in pairs(by_module) do
          for _, t in pairs(group) do
            if t.file == rel then list = group end
          end
        end
      end
    end
    if not list or type(mod) ~= "table" then return end
    for id, t in pairs(list) do
      local parent = mod
      for i = 1, #t.path - 1 do parent = type(parent) == "table" and rawget(parent, t.path[i]) or nil end
      local key = t.path[#t.path]
      local f = type(parent) == "table" and rawget(parent, key) or nil
      if type(f) == "function" and not wrapped[f] then
        local w = function(...)
          on_call(id, ...)
          return f(...)
        end
        wrapped[w] = true
        rawset(parent, key, w)
        wrapped[#wrapped + 1] = {parent, key, f, w}
      end
    end
  end
  for name, mod in pairs(package.loaded) do
    if by_module[name] then wrap_module(name, mod) end
  end
  local real = require
  require = function(name, ...)
    local r, extra = real(name, ...)
    pcall(wrap_module, name, r)
    return r, extra
  end
  return function()
    require = real
    for _, w in ipairs(wrapped) do
      if rawget(w[1], w[2]) == w[4] then rawset(w[1], w[2], w[3]) end
    end
  end
end

-- Statistical profile: a count hook samples the stack every SAMPLE VM instructions.
local SAMPLE = 2000

function M.profile(p)
  local ids, targets = p.ids or {}, p.targets or {}
  local getinfo = debug.getinfo
  local idof = setmetatable({}, {__mode = "k"})   -- function -> id or false
  local samples, self_n, total_n, callers, calls = 0, {}, {}, {}, {}
  local function id_of(f)
    local id = idof[f]
    if id == nil then
      local info = getinfo(f, "S")
      local rel = info.what == "Lua" and relpath(info.source)
      id = rel and ids[rel .. ":" .. info.linedefined] or false
      idof[f] = id
    end
    return id
  end
  local function hook()
    samples = samples + 1
    local level, last, top = 2, nil, true
    local here = {}
    while true do
      local info = getinfo(level, "f")
      if not info then break end
      local id = info.func and id_of(info.func)
      if id then
        if top then self_n[id] = (self_n[id] or 0) + 1 end
        if not here[id] then
          here[id] = true
          total_n[id] = (total_n[id] or 0) + 1
        end
        if last and last ~= id then
          callers[last] = callers[last] or {}
          callers[last][id] = true
        end
        last = id
      end
      top = false
      level = level + 1
    end
  end
  local restore = wrap_targets(targets, function(id) calls[id] = (calls[id] or 0) + 1 end)
  local t0 = os.clock()
  debug.sethook(hook, "", SAMPLE)
  local ok, res = pcall(run_workload, p.run)
  debug.sethook()
  local wall = os.clock() - t0
  restore()
  if not ok then error(res, 0) end
  local entry = res
  local all = samples > 0 and samples or 1
  local where = {}
  for key, id in pairs(ids) do where[id] = key end
  local funcs = {}
  for id, n in pairs(total_n) do
    local file, line = (where[id] or ""):match("^(.*):(%d+)$")
    local cs = {}
    for c in pairs(callers[id] or {}) do cs[#cs + 1] = c end
    table.sort(cs)
    while #cs > 8 do table.remove(cs) end
    local sf, cf = (self_n[id] or 0) / all, n / all
    funcs[#funcs + 1] = {["function"] = id, file = file, name = id:match("[^.]+$"), line = math.tointeger(line),
                         calls = calls[id] or 0, self = sf * wall, total = cf * wall, self_frac = sf,
                         cum_frac = math.min(1.0, cf), portable = portable(file, entry), callers = arr(cs)}
  end
  table.sort(funcs, function(a, b) return a.self > b.self end)
  return {wall_s = wall, profiled_s = wall, functions = arr(funcs)}
end

function M.capture(p)
  local ids, limit = p.ids or {}, p.limit or 160
  local max_elems = p.max_elems or (1 << 16)
  local want, targets = {}, {}
  for i = 1, p.functions.n do want[p.functions[i]] = true end
  for id, t in pairs(p.targets or {}) do if want[id] then targets[id] = t end end
  local samples, seen, skipped, distinct, ndistinct = {}, {}, {}, {}, {}
  for f in pairs(want) do
    samples[f], seen[f], skipped[f], distinct[f], ndistinct[f] = {}, 0, 0, {}, 0
  end
  local seed = p.seed or 0
  local state = (seed * 6364136223846793005 + 1442695040888963407) | 1
  local function rand(n)                -- 0 <= r < n
    state = state * 6364136223846793005 + 1442695040888963407
    return ((state >> 33) & 0x7FFFFFFF) % n
  end
  local function note(f, args, nparams)
    if ndistinct[f] < 100000 then
      local key = call_key(args, nparams)
      if not distinct[f][key] then distinct[f][key] = true; ndistinct[f] = ndistinct[f] + 1 end
    end
  end
  -- Only a call that takes a reservoir slot is measured in full, encoded and
  -- checked; the others are counted. Until one call is accepted every call is
  -- checked, so a function no call of which is replayable is all skipped.
  local function record(f, nparams, get)
    local args, rough = {}, 0
    for i = 1, nparams do
      local v = get(i)
      args[i] = v
      if type(v) == "table" then rough = rough + rawlen(v) end
    end
    if rough > max_elems then skipped[f] = skipped[f] + 1; return end
    local n = seen[f] + 1
    local j = n <= limit and n or rand(n) + 1
    if j > limit then
      seen[f] = n
      note(f, args, nparams)
      return
    end
    local size = 0
    for i = 1, nparams do size = size + size_of(args[i], max_elems + 1) end
    if size > max_elems then skipped[f] = skipped[f] + 1; return end
    local e = {}
    for i = 1, nparams do e[i] = enc(args[i]) end
    e = arr(e, nparams)
    if not replayable(e) then skipped[f] = skipped[f] + 1; return end
    seen[f] = n
    note(f, args, nparams)
    samples[f][j] = e
  end
  -- 1. wrappers around the functions (cheap), when the workload requires their modules
  local restore = wrap_targets(targets, function(id, ...)
    local args = table.pack(...)
    record(id, targets[id].nparams or args.n, function(i) return args[i] end)
  end)
  local ok, err = pcall(run_workload, p.run)
  restore()
  if not ok then error(err, 0) end
  -- 2. a call hook for the functions the workload reached some other way
  local rest = {}
  for f in pairs(want) do if seen[f] == 0 and skipped[f] == 0 then rest[f] = true end end
  if next(rest) then
    local getinfo = debug.getinfo
    local idof = setmetatable({}, {__mode = "k"})
    local function hook()
      local fn = getinfo(2, "f").func
      local f = idof[fn]
      if f == nil then
        local info = getinfo(fn, "S")
        local rel = info.what == "Lua" and relpath(info.source)
        f = rel and ids[rel .. ":" .. info.linedefined] or false
        if f and not rest[f] then f = false end
        idof[fn] = f
      end
      if not f then return end
      local info = getinfo(2, "u")
      if info.isvararg then skipped[f] = skipped[f] + 1; return end
      record(f, info.nparams, function(i) return select(2, debug.getlocal(4, i)) end)
    end
    debug.sethook(hook, "c")
    ok, err = pcall(run_workload, p.run)
    debug.sethook()
    if not ok then error(err, 0) end
  end
  local out = {}
  for f, s in pairs(samples) do out[f] = arr(s) end
  return {samples = out, calls = seen, skipped = skipped, distinct = ndistinct}
end

-- --------------------------------------------------------------- serving
local function serve()
  local fds = assert(os.getenv("BFA_RUNNER_FDS"), "BFA_RUNNER_FDS is not set")
  local rfd, wfd = fds:match("^(%d+),(%d+)$")
  local input = assert(io.open("/dev/fd/" .. rfd, "r"))
  local output = assert(io.open("/dev/fd/" .. wfd, "w"))
  output:setvbuf("no")
  local cwd = os.getenv("PWD")
  local function write(msg)
    output:write(encode(msg), "\n")
  end
  root = cwd
  for line in input:lines() do
    if line:match("%S") then
      local ok_req, req = pcall(decode, line)
      local rid = ok_req and req.id or NULL
      local ok, res = pcall(function()
        if not ok_req then error(req) end
        local fn = M[req.method]
        if not fn then error("unknown method " .. tostring(req.method)) end
        local params = req.params or {}
        if req.method == "hello" and params.root then root = params.root end
        return fn(params, function(it) write({id = rid, item = it}) end)
      end)
      if ok then
        write({id = rid, result = res or {}})
      else
        write({id = rid, error = type(res) == "string" and res or ("error object (" .. type(res) .. ")")})
      end
    end
  end
end

serve()
