-- Plain assertions, no test framework: `lua test/kernels_test.lua` (from the project root).
local dir = (arg and arg[0] or ""):match("^(.-)[^/]*$")
package.path = dir .. "../?.lua;" .. package.path
local K = require("kernels")

local function check(name, got, want)
  if got == want and math.type(got) == math.type(want) then return end
  if type(got) == "number" and got ~= got and want ~= want then return end
  io.stderr:write(string.format("FAIL %s: got %s (%s), want %s (%s)\n", name, tostring(got),
    tostring(math.type(got)), tostring(want), tostring(math.type(want))))
  os.exit(1)
end

check("count", K.count_eligible_bids({1.0, 2.5, 0.5, 3.0}, 1.0), 3)
check("count empty", K.count_eligible_bids({}, 1.0), 0)
check("count integers", K.count_eligible_bids({1, 2, 3}, 2), 2)
check("dot", K.dot({1.0, 2.0, 3.0}, {4.0, 5.0, 6.0}), 32.0)
check("dot short", pcall(K.dot, {1.0, 2.0}, {1.0}), false)
check("sum_squares", K.sum_squares({1, -2, 3}), 14)
check("sum_squares wraps", K.sum_squares({3037000500, 3037000500}), 2 * 3037000500 * 3037000500)
check("fnv", K.fnv1a32("abc"), 440920331)
check("fnv empty", K.fnv1a32(""), 2166136261)
local xs = {1.0, 2.0}
K.scale_in_place(xs, 2.0)
check("scale", xs[1] + xs[2] * 10, 42.0)
check("close", K.close_pairs({1.0, 1.0005, 3.0}, 0.001), 1)
check("collatz", K.collatz_steps(27), 111)
check("rms", K.rms({3.0, 4.0}), math.sqrt(12.5))
check("rms empty", K.rms({}), 0.0)
print("ok")
