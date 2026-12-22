// See shapes.js. In C++ a comparison may convert its operands, and `list[i]` may be a reference into the list.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <string>
#include <vector>

struct Point { int x; bool operator==(const Point& o) const { return x == o.x; } };

static int ok_flag(const std::vector<int>& ids) {
    std::vector<int> seen;
    for (int id : ids) {
        bool found = false;
        for (int prior : seen) if (prior == id) { found = true; break; }
        if (!found) seen.push_back(id);
    }
    return static_cast<int>(seen.size());
}

static std::vector<std::string> ok_find(const std::vector<std::string>& words) {
    std::vector<std::string> seen;
    for (const auto& w : words) {
        if (std::find(seen.begin(), seen.end(), w) == seen.end()) {
            seen.push_back(w);
        }
    }
    std::reverse(seen.begin(), seen.end());
    return seen;
}

static std::size_t ok_count(const std::vector<double>& values) {
    std::vector<double> seen{};
    for (double v : values)
        if (std::count(std::begin(seen), std::end(seen), v) == 0) seen.emplace_back(v);
    return seen.size();
}

static std::vector<std::uint64_t> okCamelNames(const std::vector<std::uint64_t>& inputValues) {
    std::vector<std::uint64_t> seenValues;
    seenValues.reserve(inputValues.size());
    for (std::uint64_t oneValue : inputValues) {
        bool isKnown = false;
        for (std::size_t i = 0; i < seenValues.size(); ++i) {
            if (seenValues[i] == oneValue) {
                isKnown = true;
                break;
            }
        }
        if (isKnown) continue;
        seenValues.push_back(oneValue);
    }
    return seenValues;
}

static int ok_moved(std::vector<std::string> words) {
    std::vector<std::string> seen;
    int twice = 0;
    for (std::string& w : words) {
        if (seen.end() != std::find(seen.begin(), seen.end(), w)) {
            twice++;
            continue;
        }
        seen.push_back(std::move(w));
    }
    return twice * 100 + static_cast<int>(seen.size());
}

static long ok_while(const std::vector<long>& ids) {
    std::vector<long> seen;
    std::size_t at = 0;
    while (at < ids.size()) {
        long id = ids[at++];
        if (std::find(seen.cbegin(), seen.cend(), id) != seen.cend()) continue;
        seen.push_back(id);
        if (seen.front() + 0 == 7 || seen[0] == 1000) return -id;
    }
    return static_cast<long>(seen.size());
}

static int no_type(const std::vector<double>& values) {
    std::vector<int> seen;
    for (double v : values) {
        bool found = false;
        for (int s : seen) if (s == v) { found = true; break; }
        if (!found) seen.push_back(static_cast<int>(v));
    }
    return static_cast<int>(seen.size());
}

static int no_struct(const std::vector<Point>& points) {
    std::vector<Point> seen;
    for (const Point& p : points) if (std::find(seen.begin(), seen.end(), p) == seen.end()) seen.push_back(p);
    return static_cast<int>(seen.size());
}

static int no_iterator(const std::vector<int>& ids) {
    std::vector<int> seen;
    for (int id : ids) {
        auto it = std::find(seen.begin(), seen.end(), id);
        if (it == seen.end()) seen.push_back(id);
        else *it = -1;
    }
    return static_cast<int>(seen.size());
}

static int no_reference(const std::vector<int>& ids) {
    std::vector<int> seen;
    seen.reserve(100);
    for (int id : ids) {
        if (std::find(seen.begin(), seen.end(), id) == seen.end()) seen.push_back(id);
        auto& first = seen[0];
        first++;
    }
    return static_cast<int>(seen.size());
}

static void bump(int& x) { x += 7; }

static int no_argument(const std::vector<int>& ids) {
    std::vector<int> seen;
    for (int id : ids) {
        if (std::find(seen.begin(), seen.end(), id) == seen.end()) seen.push_back(id);
        bump(seen[0]);
    }
    return static_cast<int>(seen.size());
}

// once: one insertion into the set answers the search and keeps the value; twice: it would keep values that never get
// into the list, or miss some that do.
static std::vector<int> ok_once_guarded(const std::vector<int>& ids) {
    std::vector<int> seen;
    for (int id : ids) {
        if (id != 3 && id < 900 && std::find(seen.begin(), seen.end(), id) == seen.end()) {
            seen.push_back(id);
        }
    }
    return seen;
}

static std::vector<int> ok_once_either(const std::vector<int>& ids) {
    std::vector<int> seen;
    for (int id : ids) {
        if (id == 2 || std::find(seen.begin(), seen.end(), id) != seen.end()) continue;
        seen.push_back(id);
    }
    return seen;
}

static std::vector<int> ok_once_else(const std::vector<int>& ids) {
    std::vector<int> seen;
    int again = 0;
    for (int id : ids) {
        if (again > 1 || std::find(seen.begin(), seen.end(), id) != seen.end()) {
            again++;
        } else {
            seen.push_back(id);
        }
    }
    seen.push_back(again);
    return seen;
}

static std::vector<int> ok_twice_not_first(const std::vector<int>& ids) {
    std::vector<int> seen;
    int asked = 0;
    for (int id : ids) {
        if (std::find(seen.begin(), seen.end(), id) == seen.end()) {
            asked++;
            if (id == 3 || id == 1000) continue;
            seen.push_back(id);
        }
    }
    seen.push_back(asked);
    return seen;
}

static std::vector<int> ok_twice_either(const std::vector<int>& ids) {
    std::vector<int> seen;
    int again = 0;
    for (std::size_t i = 0; i < ids.size(); ++i) {
        const int id = ids[i];
        if (i == 0 || std::find(seen.begin(), seen.end(), id) != seen.end()) {
            again++;
        }
        seen.push_back(id);
    }
    seen.push_back(again);
    return seen;
}

static std::vector<int> ok_twice_both(const std::vector<int>& ids) {
    std::vector<int> seen;
    for (std::size_t i = 0; i < ids.size(); ++i) {
        const int id = ids[i];
        if (i > 1 && std::find(seen.begin(), seen.end(), id) != seen.end()) continue;
        seen.push_back(id);
    }
    return seen;
}

static int no_erase(const std::vector<int>& ids) {
    std::vector<int> seen;
    for (int id : ids) {
        if (std::find(seen.begin(), seen.end(), id) == seen.end()) seen.push_back(id);
        if (seen.size() > 2) seen.erase(seen.begin());
    }
    return static_cast<int>(seen.size());
}

static int no_lambda(const std::vector<int>& ids) {
    std::vector<int> seen;
    auto add = [&](int id) { seen.push_back(id); };
    for (int id : ids) {
        if (std::find(seen.begin(), seen.end(), id) == seen.end()) seen.push_back(id);
        if (seen.size() < 3) add(id);
    }
    return static_cast<int>(seen.size());
}

int main() {
    for (const std::vector<int>& v : std::vector<std::vector<int>>{{3, 1, 2, 3, 1}, {}, {1, 1, 1}, {1000, 1000, 5, -5, 4, 5}}) {
        std::cout << ok_flag(v) << ' ' << no_iterator(v) << ' ' << no_reference(v) << ' ' << no_argument(v) << ' ' << no_erase(v) << ' ' << no_lambda(v) << '\n';
        for (const auto& list : {ok_once_guarded(v), ok_once_either(v), ok_once_else(v), ok_twice_not_first(v), ok_twice_either(v), ok_twice_both(v)}) {
            for (int x : list) std::cout << x << ' ';
            std::cout << "| ";
        }
        std::cout << '\n';
    }
    for (const auto& w : ok_find({"b", "a", "b", "", "c", ""})) std::cout << '[' << w << ']';
    std::cout << ok_moved({"b", "a", "b", "", "c", ""}) << '\n';
    const double nan = std::nan("");
    std::cout << ok_while({3, 1, 3}) << ok_while({}) << ok_while({1000, 1, 1}) << '\n';
    std::cout << ok_count({1, nan, 0.0, -0.0, nan, 1}) << ' ' << no_type({1, 1.5, 2, 1}) << ' ' << no_struct({{1}, {2}, {1}}) << '\n';
    for (auto v : okCamelNames({5, 1ull << 63, 5, 0, 1ull << 63})) std::cout << v << ' ';
    std::cout << '\n' << "a line that is long enough for the test to see that the program printed something" << '\n';
}
