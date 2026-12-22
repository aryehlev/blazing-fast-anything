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
-- A count hook samples the stack every so many VM instructions. One of them can be a call of a C function that takes
-- longer than all others, so a sample counts for the time since the last one, without what the hook itself takes, and
-- without what Lua takes to count: it does so at every instruction, and a loop of simple ones takes twice as long.
local SAMPLE = 10000

-- A function that measures how long Lua takes to count one instruction: the least of some rounds.
local function counting()
  local function work()
    local x = 0
    for i = 1, 4000 do x = (x * 31 + i) % 1000003 end
  end
  local function timed()
    local since = clock()
    work()
    return clock() - since
  end
  local instructions = 0
  sethook(function() instructions = instructions + 100 end, "", 100)
  work()
  sethook()
  return function()
    local plain, counted = math.huge, math.huge
    for _ = 1, 15 do
      plain = math.min(plain, timed())
      sethook(function() end, "", 1 << 30)
      counted = math.min(counted, timed())
      sethook()
    end
    return math.max(0, counted - plain) / instructions
  end
end

local function profile()
  local nameof = setmetatable({}, {__mode = "k"})     -- function -> its name in the plan, or false
  local rows, lost, samples = {}, 0, 0
  local count = counting()
  local before = count()
  local t0 = clock()
  local last = t0
  hook_all(function()
    local now = clock()
    local took = now - last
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
          row = {self = 0, total = 0, inner = 0, all = 0, callers = {}}
          rows[name] = row
        end
        if not inner then           -- what C does for a function is part of it
          row.self = row.self + took
          row.inner = row.inner + 1
        end
        if not here[name] then
          here[name] = true
          row.total = row.total + took
          row.all = row.all + 1
        end
        if inner and inner ~= name then rows[inner].callers[name] = true end
        inner = name
      end
      level = level + 1
    end
    last = clock()
    lost = lost + (last - now)
  end, "", SAMPLE)
  at_the_end(function()
    local whole = clock() - t0
    local step = SAMPLE * math.min(before, count())     -- the machine's speed can have changed
    lost = lost + samples * step
    for name, row in pairs(rows) do
      local names = {}
      for caller in pairs(row.callers) do names[#names + 1] = caller end
      rows[name] = {self = math.max(0, row.self - row.inner * step), total = math.max(0, row.total - row.all * step),
                    callers = arr(names)}
    end
    return {seconds = math.max(0, whole - lost), lost = lost, functions = rows}
  end)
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
