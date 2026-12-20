-- Hot paths of an (illustrative) real-time bidding service, in Lua 5.4.
-- Types are LuaLS annotations (---@param / ---@return), which BFA reads:
-- `number` is a float, `integer` an integer, `number[]` an array of floats.
local M = {}

local FNV_PRIME = 16777619
local FNV_OFFSET = 2166136261
local sqrt = math.sqrt

---@param prices number[]
---@param floor number
---@return integer
function M.count_eligible_bids(prices, floor)
  local n = 0
  for i = 1, #prices do
    if prices[i] >= floor then
      n = n + 1
    end
  end
  return n
end

---@param a number[]
---@param b number[]
---@return number
function M.dot(a, b)
  local s = 0.0
  for i = 1, #a do
    s = s + a[i] * b[i]
  end
  return s
end

---@param xs integer[]
---@return integer
function M.sum_squares(xs)
  local s = 0
  for _, x in ipairs(xs) do
    s = s + x * x
  end
  return s
end

---@param key string
---@return integer
function M.fnv1a32(key)
  local h = FNV_OFFSET
  for i = 1, #key do
    h = ((h ~ key:byte(i)) * FNV_PRIME) & 0xFFFFFFFF
  end
  return h
end

---@param xs number[]
---@param k number
function M.scale_in_place(xs, k)
  for i = 1, #xs do
    xs[i] = xs[i] * k
  end
end

---@param xs number[]
---@param eps number
---@return integer
function M.close_pairs(xs, eps)
  local n = 0
  for i = 1, #xs do
    for j = i + 1, #xs do
      if math.abs(xs[i] - xs[j]) < eps then
        n = n + 1
      end
    end
  end
  return n
end

-- Never terminates for n <= 0: bfa.toml restricts the domain.
---@param n integer
---@return integer
function M.collatz_steps(n)
  local steps = 0
  while n ~= 1 do
    if n % 2 == 0 then
      n = n // 2
    else
      n = 3 * n + 1
    end
    steps = steps + 1
  end
  return steps
end

---@param xs number[]
---@return number
function M.rms(xs)
  if #xs == 0 then
    return 0.0
  end
  local s = 0.0
  for _, x in ipairs(xs) do
    s = s + x * x
  end
  return sqrt(s / #xs)
end

return M
