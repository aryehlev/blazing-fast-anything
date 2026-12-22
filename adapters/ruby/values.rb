# frozen_string_literal: true

# Values as BFA's Ruby code writes them down (adapters/common/bfa_host.py). It needs no library: probe/bfa_probe.rb runs
# inside of the user's programs, where loading a gem can keep the program from loading its own version of it.
module BfaValues
  EXACT = 1 << 53

  def enc(v, depth = 0)
    return {"r" => "...", "ty" => v.class.name.to_s} if depth > 64
    case v
    when nil, true, false then v
    when Integer then v.abs <= EXACT ? v : {"i" => v.to_s}
    when Float then {"f" => [v].pack("G").unpack1("H*")}
    when String
      v.encoding == Encoding::UTF_8 && v.valid_encoding? ? v.dup : {"b" => v.unpack1("H*")}
    when Symbol then {"sym" => v.to_s}
    when Array then v.map { |x| enc(x, depth + 1) }
    when Hash then {"d" => v.map { |k, x| [enc(k, depth + 1), enc(x, depth + 1)] }}
    else {"r" => safe(v.inspect)[0, 200], "ty" => v.class.name.to_s}
    end
  end

  def replayable?(e)
    case e
    when Array then e.all? { |x| replayable?(x) }
    when Hash
      return false if e.key?("r")
      e.key?("d") ? e["d"].all? { |k, v| replayable?(k) && replayable?(v) } : true
    else true
    end
  end

  def size_of(v, limit)
    case v
    when Array then v.sum(1) { |x| size_of(x, limit) }
    when Hash then v.sum(1) { |k, x| size_of(k, limit) + size_of(x, limit) }
    when String then 1 + v.bytesize / 8
    else 1
    end
  end

  def safe(s)
    s.to_s.dup.force_encoding(Encoding::UTF_8).scrub("?")
  end

  def json(v)
    case v
    when nil then "null"
    when true, false, Integer then v.to_s
    when Array then "[#{v.map { |x| json(x) }.join(",")}]"
    when Hash then "{#{v.map { |k, x| "#{json(k)}:#{json(x)}" }.join(",")}}"
    when Float then v.finite? ? v.to_s : "null"
    else %("#{safe(v).gsub(/["\\\x00-\x1f]/) { |c| format("\\u%04x", c.ord) }}")
    end
  end
end
