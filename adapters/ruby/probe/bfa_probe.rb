# frozen_string_literal: true

# What BFA puts into the Ruby processes of a workload: the profiler, or a recorder of the arguments of some methods.
#
# RUBYOPT loads it before the program (-rbfa_probe, with this folder in RUBYLIB), so the workload runs as its user starts
# it: in a process of its own, with its own arguments, `DATA` and `at_exit`, and through `bundle exec` or rake too.
# BFA_RUBY_PROBE is a folder with the file `plan`; each process writes what it measured into a file of its own there, and
# bfa_adapter.py reads them. No library is loaded: `json` too can be a gem of which the program wants another version.

require_relative "../values"
$LOAD_PATH.delete(__dir__)

module BfaProbe
  Stat = Struct.new(:path, :line, :calls, :self, :total, :depth, :callers)
  Tally = Struct.new(:id, :path, :calls, :skipped, :distinct, :samples)
  LOOK = 20_000     # calls that are all looked at; later ones only when they get a place in the sample
  NAME = Module.instance_method(:name)

  class << self
    include BfaValues

    def start(dir)
      @dir = dir
      @from = Dir.pwd
      what, @root, *plan = File.read(File.join(dir, "plan"), encoding: Encoding::UTF_8).split("\n")
      send(what, plan.map { |line| line.split("\t") })
    end

    # Registered before any of the program's blocks, so it runs after them: test frameworks run all tests `at_exit`.
    def at_the_end(what)
      pid = Process.pid
      at_exit do
        next if Process.pid != pid      # a fork, which has a copy of its parent's numbers
        File.write(File.join(@dir, "#{what}-#{pid}"), json(yield))
      end
    end

    # A file as the path that Ruby gives for it: the program's own can be relative to where it was started.
    def full(path)
      File.expand_path(path, @from)
    end

    # ---------------------------------------------------------- profile
    # Times of the project's methods; what a library does for a method is part of it, and so is code without a file of its
    # own (`eval`).
    #
    # The program stands still while a call is noted down: that takes a microsecond, and many a method less. `lost` is
    # what it took so far in each thread, and the program's time is the clock's without it. Ruby's own work before the
    # block and after it cannot be seen from within. It is measured on an empty method first, as a multiple of what the
    # block takes for a method's end, because a machine's speed can change while a program runs: `inner` is the part
    # between the notes of a call's start and end, `outer` all of it (in 1/1024).
    def profile(_plan)
      mine = Hash.new { |h, path| h[path] = (file = full(path)).start_with?("#{@root}/") && File.file?(file) }
      stats = {}.compare_by_identity
      stacks = {}.compare_by_identity
      clock = Process::CLOCK_MONOTONIC
      lost = Hash.new(0).compare_by_identity
      inner = outer = within = ends = 0
      tp = TracePoint.new(:call, :return) do |t|
        since = Process.clock_gettime(clock, :nanosecond)
        thread = Thread.current
        now = since - lost[thread]
        called = t.event == :call
        if mine[t.path]
          fiber = Fiber.current         # each has a stack of its own, and so has each thread
          stack = stacks[fiber]
          if called
            s = (stats[t.defined_class] ||= {})[t.method_id] ||= Stat.new(t.path, t.lineno, 0, 0, 0, 0, {}.compare_by_identity)
            stack ||= stacks[fiber] = []
            s.calls += 1
            s.depth += 1
            s.callers[stack.last[0]] = true unless stack.empty?
            stack << [s, now, 0]
          elsif stack
            s, began, inside = stack.pop
            took = now - began - within
            s.self += took - inside
            s.depth -= 1
            s.total += took if s.depth.zero?
            if stack.empty? then stacks.delete(fiber) else stack.last[2] += took end
          end
        end
        spent = Process.clock_gettime(clock, :nanosecond) - since
        unless called
          ends += spent
          within = spent * inner >> 10
          spent += spent * outer >> 10
        end
        lost[thread] += spent
      end
      mine[__FILE__] = true
      inner, outer = cost(tp, clock, stats) { [lost[Thread.current], ends] }
      mine.delete(__FILE__)
      stats.clear
      stacks.clear
      lost.clear
      within = 0
      at_the_end("profile") do
        tp.disable
        ids = {}.compare_by_identity
        stats.each { |owner, by_name| by_name.each { |name, s| ids[s] = id_of(owner, name) } }
        methods = ids.map do |s, id|
          {"function" => id, "file" => full(s.path), "line" => s.line, "calls" => s.calls, "self" => s.self, "total" => s.total,
           "callers" => s.callers.keys.map { |c| ids[c] }}
        end
        {"lost" => lost[Thread.main], "methods" => methods}
      end
      tp.enable
    end

    def nothing(x) = x

    def nothings(count)
      i = 0
      while i < count
        nothing(i)
        i += 1
      end
    end

    # What a traced call takes beside the work in the block, as multiples of what the block takes for its end: [between
    # its two notes, all of it], in 1/1024. The middle of some rounds.
    def cost(tracer, clock, stats)
      count = 500
      rounds = Array.new(9) do
        since = Process.clock_gettime(clock, :nanosecond)
        nothings(count)
        plain = Process.clock_gettime(clock, :nanosecond) - since
        stats.clear
        tracer.enable
        lost, ends = yield
        since = Process.clock_gettime(clock, :nanosecond)
        nothings(count)
        all = Process.clock_gettime(clock, :nanosecond) - since
        now_lost, now_ends = yield
        tracer.disable
        took = [now_ends - ends, 1].max
        [(stats.each_value.first[:nothing].self << 10) / took, (all - (now_lost - lost) - plain << 10) / took]
      end
      rounds.transpose.map { |x| x.sort[x.size / 2].clamp(0, nil) }
    end

    def id_of(owner, name)
      return "#{NAME.bind_call(owner)}##{name}" if !owner.singleton_class? && NAME.bind_call(owner)
      of = owner.attached_object if owner.singleton_class?
      "#{NAME.bind_call(of)}.#{name}" if Module === of && NAME.bind_call(of)
    end

    # ---------------------------------------------------------- capture
    # Arguments of real calls, read when the method is entered, before it can change them, with a sample of the calls kept
    # for each method.
    def capture(plan)
      limit, max_elems, seed = plan.shift.map(&:to_i)
      tallies = plan.to_h { |id, *| [id, Tally.new(id, nil, 0, 0, {}, [])] }
      want = {}
      plan.each do |id, name, line, path|
        tallies[id].path = path
        (want[name.to_sym] ||= {})[line.to_i] = tallies[id]
      end
      random = Random.new(seed)
      fulls = Hash.new { |h, path| h[path] = full(path) }
      tp = TracePoint.new(:call) do |t|
        named = want[t.method_id] or next
        c = named[t.lineno] or next
        next unless c.path == fulls[t.path]
        c.calls += 1
        slot = c.samples.size < limit ? c.samples.size : random.rand(c.calls)
        next if c.calls > LOOK && (slot >= limit || c.samples.empty?)
        e = arguments(t, max_elems)
        if e.nil?
          c.skipped += 1
        else
          c.distinct[e.hash] = true if c.calls <= LOOK
          c.samples[slot] = e if slot < limit
        end
      end
      at_the_end("capture") do
        tp.disable
        {"samples" => tallies.transform_values(&:samples), "calls" => tallies.transform_values(&:calls),
         "skipped" => tallies.transform_values(&:skipped), "distinct" => tallies.transform_values { |c| c.distinct.size }}
      end
      tp.enable
    end

    def arguments(t, max_elems)
      params = t.parameters
      return nil unless params.all? { |kind, _| kind == :req }
      b = t.binding
      args = params.map { |_, n| b.local_variable_get(n) }
      return nil if !args.all? { |a| plain?(a) } || args.sum { |a| size_of(a, max_elems + 1) } > max_elems
      e = args.map { |a| enc(a) }
      e if replayable?(e)
    end

    def plain?(v, depth = 0)
      case v
      when nil, true, false, Integer, Float, String, Symbol then true
      when Array then depth < 64 && v.all? { |x| plain?(x, depth + 1) }
      when Hash then depth < 64 && v.all? { |k, x| plain?(k, depth + 1) && plain?(x, depth + 1) }
      else false
      end
    end
  end
end

BfaProbe.start(ENV["BFA_RUBY_PROBE"]) if ENV["BFA_RUBY_PROBE"]
