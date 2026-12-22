# frozen_string_literal: true

# BFA runner for Ruby: runs the project's code for BFA's Ruby adapter
# (bfa_adapter.py). The protocol is in adapters/common/bfa_host.py: JSON
# lines on the file descriptors named by BFA_RUNNER_FDS; whatever user code
# prints goes to the adapter's stderr. The adapter enforces timeouts by
# killing this process, so nothing here interrupts user code.

require "json"
require "ripper"
require_relative "values"

module BfaRunner
  Target = Struct.new(:owner, :name, :singleton, :klass)

  class << self
    include BfaValues

    attr_reader :root

    # ------------------------------------------------------------- values
    def dec(j)
      case j
      when nil, true, false, Integer, String then j
      when Float then j
      when Array then j.map { |x| dec(x) }
      when Hash
        if j.key?("f") then [j["f"]].pack("H*").unpack1("G")
        elsif j.key?("i") then Integer(j["i"], 10)
        elsif j.key?("b") then [j["b"]].pack("H*")
        elsif j.key?("t") then j["t"].map { |x| dec(x) }
        elsif j.key?("d") then j["d"].to_h { |k, v| [dec(k), dec(v)] }
        elsif j.key?("sym") then j["sym"].to_sym
        else raise ArgumentError, "cannot decode #{JSON.generate(j)[0, 80]}"
        end
      else raise ArgumentError, "cannot decode #{j.inspect[0, 80]}"
      end
    end

    def error_name(e)
      e.class.name || e.class.to_s
    end

    # --------------------------------------------------------- functions
    # "Kernels.sum" (singleton), "Kernels#sum" (instance), "Object#sum" (top level).
    def target(fn)
      if fn.include?("#")
        owner, name = fn.split("#", 2)
        single = false
      else
        owner, _, name = fn.rpartition(".")
        single = true
      end
      mod = Object.const_get(owner)
      Target.new(mod, name.to_sym, single, single ? mod.singleton_class : mod)
    end

    def receiver(t)
      return t.owner if t.singleton
      return Object.new.extend(t.owner) unless t.owner.is_a?(Class)
      return Object.new if t.owner == Object
      t.owner.allocate
    end

    # The method as currently defined, bound to a receiver.
    def current(t)
      t.klass.instance_method(t.name).bind(receiver(t))
    end

    def load_file(file)
      return if file.nil? || file.empty?
      path = File.expand_path(file, @root)
      quietly { require path }
    end

    def quietly
      verbose = $VERBOSE
      $VERBOSE = nil
      yield
    ensure
      $VERBOSE = verbose
    end

    # Core methods Ruby defines in Ruby (Integer#times, Float#abs, ...)
    # cannot be checked by the glue on each call; check them here.
    def check_core(core)
      (core || []).each do |c|
        if c.include?("#")
          cls, m = c.split("#", 2)
          um = Object.const_get(cls).instance_method(m.to_sym)
        else
          cls, m = c.split(".", 2)
          um = Object.const_get(cls).method(m.to_sym)
        end
        loc = um.source_location
        raise "#{c} is redefined (#{loc.join(":")})" unless loc.nil? || loc[0].start_with?("<internal:")
      end
    end

    def library(lib, ext)
      dlext = RbConfig::CONFIG["DLEXT"]
      return lib if File.extname(lib) == ".#{dlext}"
      # Ruby loads extensions by its own suffix (.bundle on macOS).
      @linkdir ||= Dir.mktmpdir("bfa-ruby-")
      dir = File.join(@linkdir, (@links = (@links || 0) + 1).to_s)
      Dir.mkdir(dir)
      path = File.join(dir, "#{ext}.#{dlext}")
      File.symlink(lib, path)
      path
    end

    # [callable, stats]: the reference, or a native build bound to a probe
    # class whose fallback calls the reference.
    def impl(fn, file, impl)
      load_file(file)
      t = target(fn)
      return [current(t), nil] if impl["kind"] == "reference"
      raise ArgumentError, "unknown implementation #{impl["kind"]}" unless impl["kind"] == "native"
      key = [fn, impl["lib"]]
      @natives[key] ||= begin
        check_core(impl["core"])
        orig = current(t)
        require "tmpdir"
        require "rbconfig"
        quietly { require library(impl["lib"], impl["ext"]) }
        glue = Object.const_get("BfaGlue_#{impl["ext"]}")
        bind, stats = glue.method(:bind), glue.method(:stats)
        probe = Class.new
        probe.define_method(:"__bfa_orig_#{t.name}") { |*a, **kw, &b| orig.call(*a, **kw, &b) }
        bind.call(probe, t.owner, false)
        [probe.new.method(t.name), stats]
      end
    end

    def run_one(fn, args)
      rec = {"ret" => nil, "mut" => [], "error" => nil, "fallback" => false}
      begin
        rec["ret"] = enc(fn.call(*args))
      rescue SystemStackError, NoMemoryError, StandardError, ScriptError, SystemExit => e
        rec["error"] = error_name(e)
      end
      rec
    end

    # ------------------------------------------------------------ kernels
    def m_hello(_p)
      {"runtime" => "ruby", "version" => RUBY_VERSION, "engine" => RUBY_ENGINE}
    end

    def m_parse(p)
      src = File.read(File.expand_path(p["file"], @root), encoding: "UTF-8")
      sexp = Ripper.sexp(src)
      raise SyntaxError, "#{p["file"]} does not parse" if sexp.nil?
      {"sexp" => sexp, "defs" => def_ranges(src)}
    end

    def def_ranges(src)
      out = []
      if defined?(RubyVM::AbstractSyntaxTree)
        walk = lambda do |n|
          next unless n.is_a?(RubyVM::AbstractSyntaxTree::Node)
          out << [n.first_lineno, n.last_lineno] if %i[DEFN DEFS].include?(n.type)
          n.children.each { |c| walk.call(c) }
        end
        walk.call(quietly { RubyVM::AbstractSyntaxTree.parse(src) })
        return out
      end
      begin
        require "prism"
        walk = lambda do |n|
          out << [n.location.start_line, n.location.end_line] if n.is_a?(Prism::DefNode)
          n.compact_child_nodes.each { |c| walk.call(c) }
        end
        walk.call(Prism.parse(src).value)
      rescue LoadError
        nil
      end
      out
    end

    def m_load_corpus(p)
      load_file(p["file"])
      types = p["types"]
      mut = types.each_index.select { |i| types[i].start_with?("mut_") }
      @corpora[p["id"]] = [p["cases"].map { |c| c.map { |a| dec(a) } }, mut]
      {"cases" => p["cases"].size}
    end

    def m_drop(p)
      @corpora.delete(p["id"])
      @cases.delete(p["id"])
      {}
    end

    def m_execute(p, &item)
      fn, stats = impl(p["function"], p["file"], p["impl"])
      cases, mut = @corpora.fetch(p["id"])
      (p["start"] || 0).upto(cases.size - 1) do |i|
        args = cases[i].dup
        mut.each { |k| args[k] = args[k].dup }
        before = stats ? stats.call[1] : 0
        rec = run_one(fn, args)
        rec["mut"] = mut.map { |k| enc(args[k]) }
        rec["fallback"] = stats.call[1] > before if stats
        item.call(rec)
      end
      {}
    end

    def m_bench(p)
      fn, = impl(p["function"], p["file"], p["impl"])
      cases, mut = @corpora.fetch(p["id"])
      inner = p["inner"] || 1
      clock = Process::CLOCK_MONOTONIC
      GC.start
      GC.disable
      total = 0
      begin
        if mut.empty?
          t0 = Process.clock_gettime(clock, :nanosecond)
          inner.times do
            cases.each do |a|
              fn.call(*a)
            rescue StandardError
              nil
            end
          end
          total = Process.clock_gettime(clock, :nanosecond) - t0
        else
          inner.times do
            cases.each do |a|
              args = a.dup
              mut.each { |k| args[k] = args[k].dup }
              t0 = Process.clock_gettime(clock, :nanosecond)
              begin
                fn.call(*args)
              rescue StandardError
                nil
              end
              total += Process.clock_gettime(clock, :nanosecond) - t0
            end
          end
        end
      ensure
        GC.enable
      end
      {"ns" => total}
    end

    # ------------------------------------------------------------ replay
    def m_load_cases(p)
      @cases[p["id"]] = p["cases"]
      {"cases" => p["cases"].size}
    end

    def m_run_cases(p, &item)
      fn_id = p["function"]
      load_file(p["file"])
      t = target(fn_id)
      kind = (p["impl"] || {})["kind"] || "current"
      cases = @cases.fetch(p["id"])
      run = lambda do |fn|
        (p["start"] || 0).upto([p["end"] || cases.size, cases.size].min - 1) do |i|
          args = cases[i].map { |a| dec(a) }
          rec = run_one(fn, args)
          rec["mut"] = args.map { |a| enc(a) }
          item.call(rec)
        end
      end
      case kind
      when "current" then run.call(current(t))
      when "source" then with_source(t, p["impl"]) { run.call(current(t)) }
      else raise ArgumentError, "unknown replay implementation #{kind}"
      end
      {"native" => native_status["kernels"][fn_id]}
    end

    # A mutant (or other variant) of the method, in place for the duration of the block.
    def with_source(t, imp)
      saved = :"__bfa_saved_#{t.name}"
      quietly { t.klass.send(:alias_method, saved, t.name) }
      begin
        quietly { t.owner.module_eval(imp["source"], "(bfa:#{imp["label"] || "variant"})", 1) }
        yield
      ensure
        quietly do
          t.klass.send(:alias_method, t.name, saved)
          t.klass.send(:remove_method, saved)
        end
      end
    end

    def native_status(_p = nil)
      unless File.exist?(File.join(@root, "bfa_native", "bfa_native.rb"))
        return {"present" => false, "kernels" => {}}
      end
      if defined?(::BfaNative) && ::BfaNative.respond_to?(:status)
        {"present" => true, "imported" => true, "kernels" => ::BfaNative.status}
      else
        {"present" => true, "imported" => false, "kernels" => {}}
      end
    end
    alias m_native_status native_status

    # ---------------------------------------------------------------- serve
    def serve
      fds = ENV.fetch("BFA_RUNNER_FDS").split(",").map(&:to_i)
      input = IO.new(fds[0], "r")
      @out = IO.new(fds[1], "w")
      @out.sync = true
      @corpora = {}
      @cases = {}
      @natives = {}
      @root = Dir.pwd
      [File.join(@root, "lib"), @root].each { |d| $LOAD_PATH.unshift(d) if File.directory?(d) }
      while (line = input.gets)
        req = JSON.parse(line)
        rid = req["id"]
        meth = "m_#{req["method"]}"
        begin
          raise NoMethodError, "unknown method #{req["method"]}" unless respond_to?(meth, true)
          result = send(meth, req["params"] || {}) { |it| write("id" => rid, "item" => it) }
          write("id" => rid, "result" => result)
        rescue Exception => e # rubocop:disable Lint/RescueException
          raise if e.is_a?(SignalException)
          write("id" => rid, "error" => safe("#{error_name(e)}: #{e.message}"))
        end
      end
    end

    def write(msg)
      @out.write(JSON.generate(msg) << "\n")
    end
  end
end

BfaRunner.serve if $PROGRAM_NAME == __FILE__
