# See shapes.js. In Ruby 1 == 1.0, but they are two keys of a hash.
Row = Struct.new(:id)

class Money
  attr_reader :cents
  def initialize(cents) = @cents = cents
  def ==(other) = other.is_a?(Money) && cents == other.cents
end

def ok_modifier(values)
  seen = []
  values.each do |value|
    seen << value unless seen.include?(value)
  end
  seen
end

def ok_braces(values)
  seen = Array.new
  values.each { |v| seen.push(v) if !seen.include?(v) }
  seen
end

def ok_next(values)
  seen = []
  twice = 0
  for v in values
    if seen.include? v
      twice += 1
      next
    end
    seen << v
  end
  [seen, twice, seen.size]
end

def ok_any(values)
  seen = []
  values.each_with_index do |v, i|
    next if seen.any? { |s| s == v }
    seen.push v
    return [i, seen.length] if seen.length > 7
  end
  seen
end

def ok_index(values)
  seen = []
  i = 0
  while i < values.size
    v = values[i]
    if seen.index(v).nil?
      seen.append(v)
    end
    i += 1
  end
  seen
end

def ok_method(rows)
  ids = []
  rows.each do |row|
    next if ids.include?(row.id)
    ids << row.id
  end
  ids
end

def ok_mutated(words)
  seen = []
  words.each do |w|
    seen << w unless seen.include?(w)
    w.replace("z") if seen.size == 2
  end
  seen
end

def no_delete(values)
  seen = []
  values.each do |v|
    seen << v unless seen.include?(v)
    seen.delete(2)
  end
  seen
end

def no_new(values)
  seen = []
  values.each do |v|
    seen << v unless seen.include?(v)
    seen = [] if v.nil?
  end
  seen
end

def no_alias(values)
  seen = []
  other = seen
  values.each do |v|
    seen << v unless seen.include?(v)
    other.clear if other.size > 3
  end
  seen
end

def no_later(values)
  seen = []
  drop = -> { seen.clear }
  values.each do |v|
    seen << v unless seen.include?(v)
    drop.call if v.nil?
  end
  seen
end

def no_argument(values)
  seen = []
  values.each do |v|
    seen << v unless seen.include?(v)
    shorten(seen)
  end
  seen
end

def shorten(list) = (list.pop if list.size > 2)

def no_binding(values)
  seen = []
  values.each do |v|
    seen << v unless seen.include?(v)
    binding.local_variable_set(:seen, []) if v.nil?
  end
  seen
end

o = Object.new
values = [1, "1", 1.0, Float::NAN, 2, Float::NAN, -0.0, 0, :a, "a", nil, o, o, "A", "a", 1.5, 1.5, true, 1, 2**70, 2**70, 1r, nil, [1], [1.0],
          Money.new(5), Money.new(5), "é", "é".b, "é".encode("ISO-8859-1"), "b"]
show = ->(x) { x.is_a?(Array) ? "[#{x.map(&show).join(", ")}]" : x.is_a?(Money) ? "$#{x.cents}" : x.class == Object ? "o" : x.inspect }
%i[ok_modifier ok_braces ok_next ok_any ok_index no_delete no_new no_alias no_later no_argument no_binding].each do |f|
  [values, [], [3, 1, 2, 3, 1], %w[b a b]].each { |x| puts "#{f.to_s[3..]} #{show.call(send(f, x))}" }
end
puts show.call(ok_method([Row.new(1), Row.new(1.0), Row.new("x"), Row.new("x"), Row.new(nil)]))
puts show.call(ok_mutated([+"a", +"b", +"b", +"z", +"a"]))
