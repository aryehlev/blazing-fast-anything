-- Representative workload: used for profiling, real-input capture and
-- application-level replay (its stdout must be identical with native kernels).
local dir = (arg and arg[0] or ""):match("^(.-)[^/]*$")
package.path = dir .. "?.lua;" .. package.path
local K = require("kernels")

-- a fixed linear congruential generator, so every run sees the same data
local state = 1234
local function rand()
  state = (state * 6364136223846793005 + 1442695040888963407)
  return ((state >> 11) & ((1 << 53) - 1)) / (1 << 53)
end

local function int(lo, hi)
  return lo + math.floor(rand() * (hi - lo + 1))
end

local function round(x, digits)
  local m = 10.0 ^ digits
  return math.floor(x * m + 0.5) / m
end

local total = 0
for _ = 1, 200 do
  local prices = {}
  for i = 1, 2048 do prices[i] = round(rand() * 5.0, 4) end
  local floor = round(0.5 + rand() * 2.0, 2)
  total = total + K.count_eligible_bids(prices, floor)
  local feats, weights = {}, {}
  for i = 1, 256 do
    feats[i] = rand() * 2.0 - 1.0
    weights[i] = rand() * 2.0 - 1.0
  end
  total = total + math.floor(K.dot(feats, weights) * 1000)
  local ints = {}
  for i = 1, 256 do ints[i] = int(-1000, 1000) end
  total = total + K.sum_squares(ints)
  local key = string.format("user-%d|slot-%d", int(0, 999999), int(0, 99))
  total = total ~ K.fnv1a32(key)
  K.scale_in_place(prices, 1.05)
  local window = {}
  for i = 1, 600 do window[i] = prices[i] end
  total = total + K.close_pairs(window, 0.001)
  total = total + K.collatz_steps(int(1, 50000))
  total = total + math.floor(K.rms(weights) * 1e6)
end
print(string.format("checksum %d", total))
