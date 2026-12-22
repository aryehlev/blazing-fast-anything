# frozen_string_literal: true

# Native kernels for this project, generated and verified by BlazinglyFastAnything.
#
# Each kernel in kernels.json replaces one Ruby method. The kernel is the
# verified assembly in kernels/<symbol>/kernel.s; the boundary glue (glue.s,
# also assembly) is a Ruby C extension that checks argument classes exactly,
# converts them and, for any input the kernel does not handle, calls the
# original method with the untouched arguments (and block). Behaviour is
# unchanged; only speed differs.
#
#     ruby bfa_native/build.rb      # assemble and link (clang, cc or gcc as driver)
#     BFA_DISABLE=1                 # run the original Ruby everywhere
#
# A kernel runs only on the platform it was verified for, and only if this
# CPU has every instruction-set extension its assembly may use (kernels.json
# `target`). It replaces only the method it was verified for: one edited since
# runs its own code until it is ported again. In either case, or if a kernel
# is not built or fails to load, or a core method it relies on has been
# redefined, the method stays Ruby.
#
# A program may use several ported projects: they share this module, and each
# hook says which bfa_native/ its kernels are in.
#
# Loading this reads _build/kernels.bin (written by build.rb, used only while
# kernels.json is byte for byte what it was built from) and parses no JSON;
# CPU extensions come from /proc/cpuinfo on Linux and from sysctl through the
# kernel's own glue on macOS, without starting a process.

require "rbconfig"

module BfaNative
  ARCH = {"x86_64" => "x86_64", "amd64" => "x86_64", "x64" => "x86_64", "aarch64" => "aarch64",
          "arm64" => "aarch64"}.freeze
  # macOS reports CPU features through sysctl, under other names: [cpuinfo name, macOS name]. x86-64
  # names are words of machdep.cpu.{features,leaf7_features,extfeatures}; AArch64 names are
  # hw.optional.<name> keys set to 1. BFA's engine (toolchain.rs) uses the same tables.
  DARWIN_X86 = [
    %w[pni SSE3], %w[ssse3 SSSE3], %w[sse4_1 SSE4.1], %w[sse4_2 SSE4.2], %w[popcnt POPCNT], %w[cx16 CX16],
    %w[lahf_lm LAHF], %w[movbe MOVBE], %w[avx AVX1.0], %w[avx2 AVX2], %w[fma FMA], %w[f16c F16C],
    %w[bmi1 BMI1], %w[bmi2 BMI2], %w[abm LZCNT], %w[avx512f AVX512F], %w[avx512dq AVX512DQ],
    %w[avx512bw AVX512BW], %w[avx512vl AVX512VL], %w[avx512cd AVX512CD], %w[avx512ifma AVX512IFMA],
    %w[avx512vbmi AVX512VBMI], %w[aes AES], %w[pclmulqdq PCLMULQDQ], %w[sha_ni SHA], %w[adx ADX],
    %w[rdrand RDRAND], %w[rdseed RDSEED], %w[3dnowprefetch PREFETCHW]
  ].freeze
  DARWIN_ARM = [
    %w[asimddp arm.FEAT_DotProd], %w[asimdhp arm.FEAT_FP16], %w[fphp arm.FEAT_FP16], %w[i8mm arm.FEAT_I8MM],
    %w[bf16 arm.FEAT_BF16], %w[asimdrdm arm.FEAT_RDM], %w[crc32 armv8_crc32], %w[crc32 arm.FEAT_CRC32],
    %w[atomics arm.FEAT_LSE], %w[atomics armv8_1_atomics], %w[aes arm.FEAT_AES], %w[pmull arm.FEAT_PMULL],
    %w[sha1 arm.FEAT_SHA1], %w[sha2 arm.FEAT_SHA256], %w[lrcpc arm.FEAT_LRCPC], %w[sha3 arm.FEAT_SHA3],
    %w[sha3 armv8_2_sha3], %w[sha512 arm.FEAT_SHA512], %w[sha512 armv8_2_sha512], %w[jscvt arm.FEAT_JSCVT],
    %w[fcma arm.FEAT_FCMA], %w[fcma armv8_3_compnum], %w[frint arm.FEAT_FRINTTS], %w[sve arm.FEAT_SVE],
    %w[sve2 arm.FEAT_SVE2]
  ].freeze

  @manifests = {}
  @status = {}
  @bound = {}
  @features = nil

  class << self
    # Replace the methods of `file` that the bfa_native/ at `dir` has kernels
    # for. Called from the hook block at the end of each ported file.
    def install(file, dir)
      return if ENV["BFA_DISABLE"] == "1"
      rel = File.expand_path(file).delete_prefix("#{File.dirname(dir)}/")
      kernels, current = @manifests[dir] ||= manifest(dir)
      kernels.each { |k| install_one(k, dir, current) if k["file"] == rel }
    rescue StandardError, ScriptError
      nil
    end

    # {function => {"state", "calls", "fallbacks"}} for every manifest entry
    # whose file has been loaded.
    def status
      @status.to_h do |fn, st|
        d = st.dup
        d["calls"], d["fallbacks"] = @bound[fn][0].stats if st["state"] == "native"
        [fn, d]
      end
    end

    private

    # [the kernels, whether _build/ was made from this kernels.json]
    def manifest(dir)
      text = File.binread(File.join(dir, "kernels.json"))
      built = File.join(dir, "_build", "kernels.bin")
      if File.exist?(built)
        source, kernels = Marshal.load(File.binread(built))
        return [kernels, true] if source == text
      end
      require "json"
      [JSON.parse(text)["kernels"], false]
    end

    # Whether `method` still reads as it did (`text`) when its kernel was verified.
    def unedited?(method, text)
      file, line = method.source_location
      return false unless file
      here = File.binread(file).gsub("\r\n", "\n").lines[line - 1, text.count("\n")]
      !here.nil? && here.join == text.b
    rescue SystemCallError
      false
    end

    def machine
      cpu = RbConfig::CONFIG["host_cpu"].to_s.downcase
      os = RbConfig::CONFIG["host_os"].to_s
      [ARCH.fetch(cpu, cpu), os.include?("darwin") ? "macos" : (os.include?("linux") ? "linux" : os)]
    end

    def features(glue = nil)
      return @features if @features
      feats = nil
      begin
        File.foreach("/proc/cpuinfo") do |line|
          key, _, value = line.partition(":")
          if %w[flags Features].include?(key.strip)
            feats = value.split
            break
          end
        end
      rescue SystemCallError
        arch, os = machine
        feats = darwin_features(arch, glue) if os == "macos" && glue.respond_to?(:sysctl)
      end
      @features = feats if feats || glue
      feats || []
    end

    def darwin_features(arch, glue)
      if arch == "x86_64"
        words = %w[machdep.cpu.features machdep.cpu.leaf7_features machdep.cpu.extfeatures].flat_map do |n|
          (glue.sysctl(n) || "").split("\0").first.to_s.upcase.split
        end
        DARWIN_X86.filter_map { |f, key| f if words.include?(key) }
      else
        DARWIN_ARM.filter_map do |f, key|
          v = glue.sysctl("hw.optional.#{key}")
          f if v && v.bytes.each_with_index.sum { |b, i| b << (8 * i) } == 1
        end
      end
    end

    # What this machine lacks to run a kernel built for `target` (empty: nothing).
    def missing(target, glue = nil)
      target ||= {}
      here = machine
      return ["#{target["arch"]}/#{target["os"]} (this is #{here.join("/")})"] if [target["arch"], target["os"]] != here
      need = target["features"] || []
      need.empty? ? [] : need - features(glue)
    end

    # Core methods Ruby defines in Ruby (Integer#times, Float#abs, ...) are
    # checked here; the glue re-checks the C-defined ones on every call.
    def redefined(core)
      (core || []).filter_map do |c|
        um = if c.include?("#")
               cls, m = c.split("#", 2)
               Object.const_get(cls).instance_method(m.to_sym)
             else
               cls, m = c.split(".", 2)
               Object.const_get(cls).method(m.to_sym)
             end
        loc = um.source_location
        c unless loc.nil? || loc[0].start_with?("<internal:")
      end
    end

    def target_of(fn)
      if fn.include?("#")
        owner, name = fn.split("#", 2)
        mod = Object.const_get(owner)
        [mod, mod, name.to_sym]
      else
        owner, _, name = fn.rpartition(".")
        mod = Object.const_get(owner)
        [mod, mod.singleton_class, name.to_sym]
      end
    end

    def install_one(k, dir, current)
      fn = k["function"]
      ext = k["ext"]
      owner, klass, name = begin
        target_of(fn)
      rescue NameError
        @status[fn] = {"state" => "missing"}
        return
      end
      unless klass.method_defined?(name, false) || klass.private_method_defined?(name, false)
        @status[fn] = {"state" => "missing"}
        return
      end
      if klass.protected_method_defined?(name, false)
        @status[fn] = {"state" => "protected method: kept Ruby"}
        return
      end
      lacking = missing((k["target"] || {}).merge("features" => []))
      return @status[fn] = {"state" => "unsupported-cpu", "missing" => lacking} unless lacking.empty?
      path = File.join(dir, "_build", "#{ext}.#{RbConfig::CONFIG["DLEXT"]}")
      return @status[fn] = {"state" => "not built (run ruby bfa_native/build.rb)", "ext" => ext} unless current && File.exist?(path)
      unless unedited?(klass.instance_method(name), k["text"])
        return @status[fn] = {"state" => "edited since its kernel was verified: runs as Ruby"}
      end
      changed = redefined(k["core"])
      return @status[fn] = {"state" => "core methods redefined: #{changed.join(", ")}"} unless changed.empty?
      begin
        # Loading runs only the glue's Init, which uses the baseline ISA. A file
        # loaded again redefines its methods: they are bound again.
        require path
        glue = Object.const_get("BfaGlue_#{ext}")
      rescue StandardError, ScriptError => e
        return @status[fn] = {"state" => "load failed: #{e.message}", "ext" => ext}
      end
      lacking = missing(k["target"], glue)
      # Never run instructions this CPU may not have: keep the original.
      return @status[fn] = {"state" => "unsupported-cpu", "missing" => lacking} unless lacking.empty?
      verbose = $VERBOSE
      begin
        $VERBOSE = nil
        release(fn, klass, name)
        klass.send(:alias_method, :"__bfa_orig_#{name}", name)
        glue.bind(klass, owner, klass.private_method_defined?(name, false))
      rescue StandardError => e
        return @status[fn] = {"state" => "not bound: #{e.message}", "ext" => ext}
      ensure
        $VERBOSE = verbose
      end
      @bound[fn] = [glue, klass, klass.instance_method(name)]
      @status[fn] = {"state" => "native", "ext" => ext}
    end

    # A kernel serves one copy of its method. When its file is loaded again for a new module (as code
    # reloaders do), the older copy goes back to Ruby.
    def release(fn, klass, name)
      _, old, method = @bound.delete(fn)
      return if old.nil? || old.equal?(klass) || (old.instance_method(name) rescue nil) != method
      old.send(:alias_method, name, :"__bfa_orig_#{name}")
    end
  end
end
