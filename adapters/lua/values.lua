-- The JSON and the values of BFA's Lua code (see adapters/common/bfa_host.py). Values cross exactly: integers as
-- numbers (or {"i": "<decimal>"} past 2^53), floats as {"f": "<16 hex digits of the IEEE bits>"}, strings as
-- {"b": "<hex>"}, sequences as arrays and other tables as {"d": [[k, v], ...]}. runner.lua and probe.lua load this file.

local EXACT = 1 << 53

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

return {NULL = NULL, arr = arr, decode = decode, encode = encode, dec = dec, enc = enc, replayable = replayable,
        size_of = size_of, call_key = call_key}
