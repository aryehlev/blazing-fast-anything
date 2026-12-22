-- What BFA puts into the Lua processes of a workload: the profiler, or a recorder of the arguments of some functions.
--
-- `lua` runs this file before the program (LUA_INIT_5_4), so the workload runs as its user starts it: in a process of
-- its own, as the main chunk, with its own arguments. BFA_LUA_PROBE is a folder with the file `plan`; each process
-- writes what it measured into a file of its own there, and bfa_adapter.py reads them. BFA_LUA_INIT is what the user's
-- own LUA_INIT was.

local dir, own = os.getenv("BFA_LUA_PROBE"), os.getenv("BFA_LUA_INIT")
if not dir then return end
local getinfo, getlocal, sethook, clock = debug.getinfo, debug.getlocal, debug.sethook, os.clock
local V = dofile(getinfo(1, "S").source:match("^@(.*/)") .. "values.lua")
local arr, enc = V.arr, V.enc

local plan
do
  local f = assert(io.open(dir .. "/plan"))
  plan = V.decode(f:read("a"))
  f:close()
end

-- A hook counts for one coroutine: each new one gets it when it starts.
local function hook_all(hook, mask, count)
  local create, wrap = coroutine.create, coroutine.wrap
  coroutine.create = function(f)
    local co = create(f)
    sethook(co, hook, mask, count)
    return co
  end
  coroutine.wrap = function(f)
    return wrap(type(f) ~= "function" and f or function(...)
      sethook(hook, mask, count)
      return f(...)
    end)
  end
  sethook(hook, mask, count)
end

-- When the program ends: by `os.exit`, or when Lua closes its state, which runs the finalizer of every object.
local function at_the_end(result)
  local done = false
  local function finish()
    if done then return end
    done = true
    sethook()
    local name = os.tmpname()       -- Lua does not know its process: only for a name that no other process has
    os.remove(name)
    local f = assert(io.open(dir .. "/" .. plan.what .. "-" .. name:match("[^/\\]+$"), "w"))
    f:write(V.encode(result()))
    f:close()
  end
  local exit = os.exit
  os.exit = function(...)
    finish()
    return exit(...)
  end
  debug.getregistry()["bfa probe"] = setmetatable({}, {__gc = finish})
end

-- The function of the plan ("<file>:<line>" -> its name) that a Lua function is, or false.
local function known_as(f, known)
  local info = getinfo(f, "S")
  if info.what == "C" or info.source:sub(1, 1) ~= "@" then return false end
  local p = info.source:sub(2)
  if p:sub(1, 1) ~= "/" then p = plan.root .. "/" .. p end
  p = p:gsub("//+", "/")
  while p:find("/./", 1, true) do p = p:gsub("/%./", "/") end
  repeat
    local n
    p, n = p:gsub("/[^/]+/%.%./", "/", 1)
  until n == 0
  return known[p .. ":" .. info.linedefined] or false
end

-- ------------------------------------------------------------- profile
-- A count hook samples the stack every so many VM instructions.
local SAMPLE = 2000

local function profile()
  local nameof = setmetatable({}, {__mode = "k"})     -- function -> its name in the plan, or false
  local rows, samples = {}, 0
  local t0
  hook_all(function()
    samples = samples + 1
    local level, inner, here = 2, nil, {}
    while true do
      local info = getinfo(level, "f")
      if not info then break end
      local f = info.func
      local name = nameof[f]
      if name == nil then
        name = known_as(f, plan.functions)
        nameof[f] = name
      end
      if name then
        local row = rows[name]
        if not row then
          row = {self = 0, total = 0, callers = {}}
          rows[name] = row
        end
        if not inner then row.self = row.self + 1 end      -- what C does for a function is part of it
        if not here[name] then
          here[name] = true
          row.total = row.total + 1
        end
        if inner and inner ~= name then rows[inner].callers[name] = true end
        inner = name
      end
      level = level + 1
    end
  end, "", SAMPLE)
  at_the_end(function()
    for _, row in pairs(rows) do
      local names = {}
      for name in pairs(row.callers) do names[#names + 1] = name end
      row.callers = arr(names)
    end
    return {seconds = clock() - t0, samples = samples, functions = rows}
  end)
  t0 = clock()
end

-- ------------------------------------------------------------- capture
-- Arguments of real calls, read when the function is entered, with a sample of the calls kept for each function.
local LOOK = 20000      -- calls that are all looked at; later ones only when they get a place in the sample

local function capture()
  local limit, max_elems = plan.limit, plan.max_elems
  local tallies, out = {}, {samples = {}, calls = {}, skipped = {}, distinct = {}}
  for at, id in pairs(plan.functions) do tallies[at] = {id = id, calls = 0, skipped = 0, keys = {}, distinct = 0, samples = {}} end
  local state = (plan.seed * 6364136223846793005 + 1442695040888963407) | 1
  local function rand(n)                -- 0 <= r < n; the program's own random numbers stay as they are
    state = state * 6364136223846793005 + 1442695040888963407
    return ((state >> 33) & 0x7FFFFFFF) % n
  end
  local function look(c, args, n, slot)
    local size = 0
    for i = 1, n do size = size + V.size_of(args[i], max_elems + 1) end
    if size > max_elems then return false end
    if c.calls <= LOOK then
      local key = V.call_key(args, n)
      if not c.keys[key] then c.keys[key], c.distinct = true, c.distinct + 1 end
    end
    if slot <= limit then               -- only a call that gets a place is encoded
      local e = {}
      for i = 1, n do e[i] = enc(args[i]) end
      e = arr(e, n)
      if not V.replayable(e) then return false end
      c.samples[slot] = e
    end
    return true
  end
  local tallyof = setmetatable({}, {__mode = "k"})
  hook_all(function()
    local f = getinfo(2, "f").func
    local c = tallyof[f]
    if c == nil then
      c = known_as(f, tallies)
      tallyof[f] = c
    end
    if not c then return end
    c.calls = c.calls + 1
    local kept = #c.samples
    local slot = kept < limit and kept + 1 or rand(c.calls) + 1
    if c.calls > LOOK and (slot > limit or kept == 0) then return end
    local info = getinfo(2, "u")
    local args = {}
    if not info.isvararg then
      for i = 1, info.nparams do
        local _, v = getlocal(2, i)
        args[i] = v
      end
    end
    if info.isvararg or not look(c, args, info.nparams, slot) then c.skipped = c.skipped + 1 end
  end, "c")
  at_the_end(function()
    for _, c in pairs(tallies) do
      out.samples[c.id], out.calls[c.id], out.skipped[c.id], out.distinct[c.id] = arr(c.samples), c.calls, c.skipped, c.distinct
    end
    return out
  end)
end

if plan.what == "profile" then profile() else capture() end

if own and own:sub(1, 1) == "@" then
  dofile(own:sub(2))
elseif own then
  assert(load(own, "=LUA_INIT"))()
end
