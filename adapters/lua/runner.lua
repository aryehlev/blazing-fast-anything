-- BFA runner for Lua 5.4: runs user code for the Lua adapter (bfa_adapter.py).
--
-- Speaks the runner protocol of adapters/common/bfa_host.py: JSON lines on
-- the two file descriptors named by BFA_RUNNER_FDS ("<in>,<out>"), so that
-- whatever user code prints cannot corrupt them; values.lua has the values.
--
-- A function is found from its target ({file, module, kind, path, line}):
-- a field of the table a module returns, or a global. The adapter sends it
-- with every request.

local unpack = table.unpack
local V = dofile(debug.getinfo(1, "S").source:match("^@(.*/)") .. "values.lua")
local NULL, arr, decode, encode, dec, enc = V.NULL, V.arr, V.decode, V.encode, V.dec, V.enc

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
