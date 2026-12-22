-- Native kernels for this project, generated and verified by BlazinglyFastAnything.
--
-- Each kernel in kernels.json replaces one Lua function: a field of the
-- table a module returns, or a global. The kernel is the verified assembly in
-- kernels/<symbol>/kernel.s; the boundary glue (glue.s, also assembly) is a
-- Lua C module that checks argument types and subtypes exactly, converts them
-- and, for any input the kernel does not handle, calls the original function
-- with the untouched arguments. Behaviour is unchanged; only speed differs.
--
--     lua bfa_native/build.lua      -- assemble and link (clang, cc or gcc as driver)
--     BFA_DISABLE=1                 -- run the original Lua everywhere
--
-- A kernel runs only on the platform it was verified for, and only if this
-- CPU has every instruction-set extension its assembly may use (kernels.json
-- `target`). Otherwise, or if a kernel is not built or fails to load, or the
-- function is no longer the verified definition (its lines in the source file
-- differ, or the file cannot be read), the function stays Lua.
-- Code that copied the function into a local before its module finished
-- loading keeps calling the original.
--
-- Each ported project has a runtime of its own, even where one program uses
-- several; require("bfa_native") gives the one that was loaded first.
--
-- Loading this reads _build/kernels.lua (written by build.lua, used only
-- while kernels.json is byte for byte what it was built from) and parses no
-- JSON; CPU extensions come from /proc/cpuinfo on Linux and from sysctl
-- through the kernel's own glue on macOS, without starting a process.

local HERE = debug.getinfo(1, "S").source:match("^@(.-)[^/\\]*$") or ""
local BUILD = HERE .. "_build/"

local ARCH = {x86_64 = "x86_64", amd64 = "x86_64", x64 = "x86_64", aarch64 = "aarch64", arm64 = "aarch64"}
-- macOS reports CPU features through sysctl, under other names: {cpuinfo name, macOS name}. x86-64
-- names are words of machdep.cpu.{features,leaf7_features,extfeatures}; AArch64 names are
-- hw.optional.<name> flags.
local DARWIN_X86 = {
  {"pni", "SSE3"}, {"ssse3", "SSSE3"}, {"sse4_1", "SSE4.1"}, {"sse4_2", "SSE4.2"}, {"popcnt", "POPCNT"},
  {"cx16", "CX16"}, {"lahf_lm", "LAHF"}, {"movbe", "MOVBE"}, {"avx", "AVX1.0"}, {"avx2", "AVX2"}, {"fma", "FMA"},
  {"f16c", "F16C"}, {"bmi1", "BMI1"}, {"bmi2", "BMI2"}, {"abm", "LZCNT"}, {"avx512f", "AVX512F"},
  {"avx512dq", "AVX512DQ"}, {"avx512bw", "AVX512BW"}, {"avx512vl", "AVX512VL"}, {"avx512cd", "AVX512CD"},
  {"avx512ifma", "AVX512IFMA"}, {"avx512vbmi", "AVX512VBMI"}, {"aes", "AES"}, {"pclmulqdq", "PCLMULQDQ"},
  {"sha_ni", "SHA"}, {"adx", "ADX"}, {"rdrand", "RDRAND"}, {"rdseed", "RDSEED"}, {"3dnowprefetch", "PREFETCHW"},
}
local DARWIN_ARM = {
  {"asimddp", "arm.FEAT_DotProd"}, {"asimdhp", "arm.FEAT_FP16"}, {"fphp", "arm.FEAT_FP16"},
  {"i8mm", "arm.FEAT_I8MM"}, {"bf16", "arm.FEAT_BF16"}, {"asimdrdm", "arm.FEAT_RDM"}, {"crc32", "armv8_crc32"},
  {"crc32", "arm.FEAT_CRC32"}, {"atomics", "arm.FEAT_LSE"}, {"atomics", "armv8_1_atomics"},
  {"aes", "arm.FEAT_AES"}, {"pmull", "arm.FEAT_PMULL"}, {"sha1", "arm.FEAT_SHA1"}, {"sha2", "arm.FEAT_SHA256"},
  {"lrcpc", "arm.FEAT_LRCPC"}, {"sha3", "arm.FEAT_SHA3"}, {"sha3", "armv8_2_sha3"}, {"sha512", "arm.FEAT_SHA512"},
  {"sha512", "armv8_2_sha512"}, {"jscvt", "arm.FEAT_JSCVT"}, {"fcma", "arm.FEAT_FCMA"},
  {"fcma", "armv8_3_compnum"}, {"frint", "arm.FEAT_FRINTTS"}, {"sve", "arm.FEAT_SVE"}, {"sve2", "arm.FEAT_SVE2"},
}

local M = {}
local status, glues, originals = {}, {}, {}
local cpu                                  -- {arch, os, features} once known

local function read(path)
  local f = io.open(path, "rb")
  if not f then return nil end
  local s = f:read("a")
  f:close()
  return s
end

local function exists(path)
  local f = io.open(path, "rb")
  if f then f:close() end
  return f ~= nil
end

-- Linux: everything from /proc/cpuinfo. Elsewhere (macOS) the architecture and
-- features come from sysctl, through a kernel's glue once one is loaded.
local function linux_cpu()
  local text = read("/proc/cpuinfo")
  if not text then return nil end
  local x86 = text:match("\nflags%s*:([^\n]*)") or text:match("^flags%s*:([^\n]*)")
  local arm = text:match("\nFeatures%s*:([^\n]*)") or text:match("^Features%s*:([^\n]*)")
  local words, set = x86 or arm or "", {}
  for w in words:gmatch("%S+") do set[w] = true end
  return {arch = x86 and "x86_64" or (arm and "aarch64" or "?"), os = "linux", features = set}
end

local function darwin_cpu(glue)
  if type(glue) ~= "table" or not glue.sysctl then return nil end
  local arch = ARCH[(glue.sysctl("hw.machine") or ""):gsub("%z.*", "")] or "?"
  local set = {}
  if arch == "x86_64" then
    local words = {}
    for _, n in ipairs({"machdep.cpu.features", "machdep.cpu.leaf7_features", "machdep.cpu.extfeatures"}) do
      for w in ((glue.sysctl(n) or ""):gsub("%z.*", "")):upper():gmatch("%S+") do words[w] = true end
    end
    for _, p in ipairs(DARWIN_X86) do if words[p[2]] then set[p[1]] = true end end
  else
    for _, p in ipairs(DARWIN_ARM) do
      local v = glue.sysctl("hw.optional." .. p[2])
      if v then
        local n = 0
        for i = #v, 1, -1 do n = n * 256 + v:byte(i) end
        if n == 1 then set[p[1]] = true end
      end
    end
  end
  return {arch = arch, os = "macos", features = set}
end

-- What this machine lacks to run a kernel built for `target` (nil: nothing).
local function lacking(target, here)
  if target.arch ~= here.arch or target.os ~= here.os then
    return {target.arch .. "/" .. target.os .. " (this is " .. here.arch .. "/" .. here.os .. ")"}
  end
  local miss = {}
  for _, f in ipairs(target.features or {}) do
    if not here.features[f] then miss[#miss + 1] = f end
  end
  return #miss > 0 and miss or nil
end

local function manifest()
  local text = read(HERE .. "kernels.json")
  if not text or not exists(BUILD .. "kernels.lua") then return {} end
  local ok, built = pcall(dofile, BUILD .. "kernels.lua")
  if not ok or type(built) ~= "table" or built.source ~= text then return {} end  -- rebuild: lua bfa_native/build.lua
  return built.kernels
end

local function same_file(source, file)
  if type(source) ~= "string" or source:sub(1, 1) ~= "@" then return false end
  local p = source:sub(2):gsub("\\", "/")
  return p == file or p:sub(-(#file + 1)) == "/" .. file
end

-- Whether the function's lines in the file it was loaded from, where it begins at line `at`, are the ones
-- that were verified.
local function same_text(source, at, k)
  local text = read(source:sub(2))
  if not text then return false end
  local lines, n = {}, k.line - at  -- line numbers as they were then
  for line in (text .. "\n"):gmatch("(.-)\r?\n") do
    n = n + 1
    if n >= k.first then lines[#lines + 1] = line end
    if n == k.last then break end
  end
  return table.concat(lines, "\n") .. "\n" == k.text
end

local function install_one(k, tbl, env)
  local fn = k["function"]
  local holder = k.kind == "field" and tbl or env
  local parent = holder
  for i = 1, #k.path - 1 do
    parent = type(parent) == "table" and parent[k.path[i]] or nil
  end
  local name = k.path[#k.path]
  local orig = type(parent) == "table" and parent[name] or nil
  if type(orig) ~= "function" then
    status[fn] = {state = "missing"}
    return
  end
  local info = debug.getinfo(orig, "Su")
  if info.what ~= "Lua" or info.nparams ~= k.nparams or info.isvararg
      or not same_file(info.source, k.file) or not same_text(info.source, info.linedefined, k) then
    status[fn] = {state = "changed: not the verified definition"}
    return
  end
  local target = k.target or {}
  if cpu and cpu.os == "linux" then
    local miss = lacking({arch = target.arch, os = target.os}, cpu)
    if miss then
      status[fn] = {state = "unsupported-cpu", missing = miss}
      return
    end
  end
  local path = BUILD .. k.ext .. ".so"
  if not exists(path) then
    status[fn] = {state = "not built", ext = k.ext}
    return
  end
  local loader, err = package.loadlib(path, "luaopen_" .. k.ext)
  if not loader then
    status[fn] = {state = "load failed: " .. tostring(err), ext = k.ext}
    return
  end
  local ok, glue = pcall(loader)
  if not ok or type(glue) ~= "table" then
    status[fn] = {state = "load failed: " .. tostring(glue), ext = k.ext}
    return
  end
  cpu = cpu or darwin_cpu(glue)
  local miss = {"an unknown CPU"}
  if cpu then miss = lacking(target, cpu) end
  if miss then
    status[fn] = {state = "unsupported-cpu", missing = miss}
    return
  end
  local bound
  ok, bound = pcall(glue.bind, orig)
  if not ok then
    status[fn] = {state = "not bound: " .. tostring(bound), ext = k.ext}
    return
  end
  parent[name] = bound
  glues[fn], originals[fn] = glue, orig
  status[fn] = {state = "native", ext = k.ext}
end

-- Called by the hook at the end of each ported file: `tbl` is the table the
-- module returns (nil when it defines globals), `env` the file's _ENV.
function M.install(file, tbl, env)
  if os.getenv("BFA_DISABLE") == "1" or package.config:sub(1, 1) ~= "/" then return end
  pcall(function()
    cpu = cpu or linux_cpu()
    for _, k in ipairs(manifest()) do
      if k.file == file then install_one(k, tbl, env) end
    end
  end)
end

-- {function => {state, calls, fallbacks}} for every kernel a hook has seen
function M.status()
  local out = {}
  for fn, st in pairs(status) do
    local d = {}
    for k, v in pairs(st) do d[k] = v end
    if st.state == "native" and glues[fn] then d.calls, d.fallbacks = glues[fn].stats() end
    out[fn] = d
  end
  return out
end

-- The original Lua function a kernel replaced (nil if none).
function M.original(fn)
  return originals[fn]
end

package.loaded.bfa_native = package.loaded.bfa_native or M
return M
