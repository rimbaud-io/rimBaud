// Copyright 2026 Freiquell e.V., Fichtestraße 1-4, 08451 Crimmitschau, GERMANY www.rimbaud.io
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// bladeRunner. BTC only. Listens to Binance candles, records them, and
// reads a Wyckoff distribution plus a few simple shapes. Sends no order.

#include "https.hpp"

#include <nlohmann/json.hpp>

#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/keysym.h>
#include <X11/cursorfont.h>

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <map>
#include <sstream>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

using nlohmann::json;

struct Candle {
    long long t = 0;
    double o = 0, h = 0, l = 0, c = 0, v = 0;
};

struct Rect { int x = 0, y = 0, w = 0, h = 0; };

struct Read {
    std::string phase = "no distribution";
    std::string easy;
    int confidence = 0;
    double bc = 0, ar = 0, mid = 0;
    int bc_i = -1, ar_i = -1, psy_i = -1, st_i = -1;
    int utad_i = -1, sow_i = -1, lpsy_i = -1;
    std::string note = "not enough of the schematic yet";
};

static std::string repo_root() {
    char self[4096];
    ssize_t n = readlink("/proc/self/exe", self, sizeof(self) - 1);
    if (n > 0) {
        self[n] = 0;
        std::string p(self);
        auto cut = p.rfind('/');
        if (cut != std::string::npos) p = p.substr(0, cut);
        cut = p.rfind('/');
        if (cut != std::string::npos) return p.substr(0, cut);
    }
    return ".";
}

static std::string ascii(std::string s) {
    for (char& ch : s) if (static_cast<unsigned char>(ch) < 32 || static_cast<unsigned char>(ch) > 126) ch = ' ';
    return s;
}

static std::string utc_stamp(long long ms) {
    if (ms <= 0) return "-";
    time_t sec = static_cast<time_t>(ms / 1000);
    struct tm tm{};
    gmtime_r(&sec, &tm);
    char buf[40];
    snprintf(buf, sizeof(buf), "%04d-%02d-%02d %02d:%02d UTC",
             tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min);
    return buf;
}

static std::string now_utc() {
    return utc_stamp(static_cast<long long>(time(nullptr)) * 1000LL);
}

static bool iv_ok(const std::string& iv) {
    return iv == "15m" || iv == "1h" || iv == "4h";
}

static std::vector<Candle> parse_binance(const std::string& body) {
    std::vector<Candle> out;
    json j;
    try { j = json::parse(body.empty() ? "[]" : body); } catch (...) { return out; }
    if (!j.is_array()) return out;
    for (auto& row : j) {
        if (!row.is_array() || row.size() < 6) continue;
        Candle c;
        try {
            auto num = [](const json& x) -> double {
                if (x.is_number()) return x.get<double>();
                if (x.is_string()) return std::stod(x.get<std::string>());
                return 0;
            };
            if (row[0].is_number()) c.t = row[0].get<long long>();
            else if (row[0].is_string()) c.t = std::stoll(row[0].get<std::string>());
            c.o = num(row[1]); c.h = num(row[2]); c.l = num(row[3]);
            c.c = num(row[4]); c.v = num(row[5]);
        } catch (...) { continue; }
        if (c.t > 0 && c.h > 0 && c.l > 0) out.push_back(c);
    }
    return out;
}

static std::vector<Candle> fetch_btc(const std::string& iv, std::string& err) {
    std::string use = iv_ok(iv) ? iv : "1h";
    auto path = "/api/v3/klines?symbol=BTCUSDT&interval=" + use + "&limit=500";
    auto r = https_request("api.binance.com", 443, "GET", path);
    if (!r.error.empty()) { err = r.error; return {}; }
    if (r.status != 200) { err = "binance HTTP " + std::to_string(r.status); return {}; }
    err.clear();
    return parse_binance(r.body);
}

static std::string tape_path(const std::string& iv) {
    return repo_root() + "/conf/bladerunner/btc_" + iv + ".jsonl";
}

static std::string status_path() {
    return repo_root() + "/conf/bladerunner/status.json";
}

static void ensure_dir() {
    std::string dir = repo_root() + "/conf/bladerunner";
    mkdir(dir.c_str(), 0755);
}

static std::vector<Candle> load_tape(const std::string& path) {
    std::vector<Candle> out;
    std::ifstream in(path);
    if (!in) return out;
    std::string line;
    while (std::getline(in, line)) {
        if (line.empty()) continue;
        try {
            auto j = json::parse(line);
            Candle c;
            c.t = j.value("t", 0LL);
            c.o = j.value("o", 0.0);
            c.h = j.value("h", 0.0);
            c.l = j.value("l", 0.0);
            c.c = j.value("c", 0.0);
            c.v = j.value("v", 0.0);
            if (c.t > 0 && c.h > 0) out.push_back(c);
        } catch (...) {}
    }
    return out;
}

static std::vector<Candle> merge_tape(const std::string& iv, const std::vector<Candle>& fresh) {
    ensure_dir();
    std::map<long long, Candle> by_t;
    for (auto& c : load_tape(tape_path(iv))) by_t[c.t] = c;
    for (auto& c : fresh) if (c.t > 0) by_t[c.t] = c;
    std::vector<Candle> all;
    all.reserve(by_t.size());
    for (auto& kv : by_t) all.push_back(kv.second);
    const size_t cap = 4000;
    if (all.size() > cap) all.erase(all.begin(), all.end() - static_cast<long>(cap));
    std::ofstream out(tape_path(iv), std::ios::trunc);
    for (auto& c : all) {
        out << "{\"t\":" << c.t
            << ",\"o\":" << c.o << ",\"h\":" << c.h
            << ",\"l\":" << c.l << ",\"c\":" << c.c
            << ",\"v\":" << c.v << "}\n";
    }
    return all;
}

static bool swing_high(const std::vector<Candle>& cs, int i, int wing) {
    if (i < wing || i + wing >= static_cast<int>(cs.size())) return false;
    if (cs[i].h <= cs[i - 1].h || cs[i].h <= cs[i + 1].h) return false;
    for (int k = 1; k <= wing; ++k) {
        if (cs[i].h < cs[i - k].h || cs[i].h < cs[i + k].h) return false;
    }
    return true;
}

static bool swing_low(const std::vector<Candle>& cs, int i, int wing) {
    if (i < wing || i + wing >= static_cast<int>(cs.size())) return false;
    if (cs[i].l >= cs[i - 1].l || cs[i].l >= cs[i + 1].l) return false;
    for (int k = 1; k <= wing; ++k) {
        if (cs[i].l > cs[i - k].l || cs[i].l > cs[i + k].l) return false;
    }
    return true;
}

static std::vector<int> swing_indexes(const std::vector<Candle>& cs, int from, int to, int wing, bool highs) {
    std::vector<int> ix;
    int n = static_cast<int>(cs.size());
    if (from < 0) from = 0;
    if (to > n) to = n;
    for (int i = from; i < to; ++i)
        if (highs ? swing_high(cs, i, wing) : swing_low(cs, i, wing)) ix.push_back(i);
    return ix;
}

static std::string easy_pattern(const std::vector<Candle>& cs) {
    int n = static_cast<int>(cs.size());
    if (n < 20) return "";
    int from = std::max(0, n - 80);
    auto highs = swing_indexes(cs, from, n, 2, true);
    auto lows = swing_indexes(cs, from, n, 2, false);
    if (highs.size() >= 2) {
        int a = highs[highs.size() - 2];
        int b = highs[highs.size() - 1];
        double ha = cs[a].h, hb = cs[b].h;
        double near = std::min(ha, hb);
        if (near > 0 && std::fabs(ha - hb) / near <= 0.004) {
            double trough = cs[a].l;
            for (int i = a; i <= b; ++i) trough = std::min(trough, cs[i].l);
            if ((near - trough) / near >= 0.012 && cs.back().c < trough)
                return "double top";
        }
    }
    if (highs.size() >= 3 && lows.size() >= 3) {
        int h0 = highs[highs.size() - 3], h1 = highs[highs.size() - 2], h2 = highs[highs.size() - 1];
        int l0 = lows[lows.size() - 3], l1 = lows[lows.size() - 2], l2 = lows[lows.size() - 1];
        bool lower = cs[h0].h > cs[h1].h * 1.0015 && cs[h1].h > cs[h2].h * 1.0015
            && cs[l0].l > cs[l1].l && cs[l1].l > cs[l2].l;
        bool higher = cs[h2].h > cs[h1].h * 1.0015 && cs[h1].h > cs[h0].h * 1.0015
            && cs[l2].l > cs[l1].l && cs[l1].l > cs[l0].l;
        if (lower) return "lower highs";
        if (higher) return "higher highs";
    }
    int box = std::min(n, 36);
    double hi = cs[n - box].h, lo = cs[n - box].l;
    for (int i = n - box; i < n; ++i) {
        hi = std::max(hi, cs[i].h);
        lo = std::min(lo, cs[i].l);
    }
    double mid = (hi + lo) / 2.0;
    if (mid > 0 && (hi - lo) / mid < 0.018) return "tight range";
    return "";
}

// Classic distribution: advance, buying climax, automatic reaction,
// secondary test, upthrust after distribution, sign of weakness,
// last point of supply, then markdown. A missing piece stays unnamed.
static Read read_distribution(const std::vector<Candle>& all) {
    Read rd;
    int n = static_cast<int>(all.size());
    if (n < 48) {
        rd.note = "recording — need 48 closed bars before a distribution read";
        rd.easy = easy_pattern(all);
        return rd;
    }
    int from = std::max(0, n - 160);
    const int wing = 2;
    int bc = -1;
    int search_to = n - 6;
    for (int i = from + wing; i < search_to; ++i) {
        if (!swing_high(all, i, wing)) continue;
        if (bc < 0) { bc = i; continue; }
        // A later wick through the climax that closes back under it is the
        // upthrust, not a new climax.
        if (all[i].h > all[bc].h && all[i].c <= all[bc].h) continue;
        if (all[i].h >= all[bc].h) bc = i;
    }
    if (bc < 0) {
        rd.easy = easy_pattern(all);
        rd.note = "no buying climax in this window";
        return rd;
    }
    int left = std::max(from, bc - 24);
    double prior_lo = all[left].l;
    double prior_vol = 0;
    int prior_n = 0;
    for (int i = left; i < bc; ++i) {
        prior_lo = std::min(prior_lo, all[i].l);
        prior_vol += all[i].v;
        prior_n++;
    }
    double avg_vol = prior_n > 0 ? prior_vol / prior_n : all[bc].v;
    double rise = prior_lo > 0 ? (all[bc].h - prior_lo) / prior_lo : 0;
    if (rise < 0.02) {
        rd.easy = easy_pattern(all);
        rd.note = "the high has no advance in front of it";
        return rd;
    }
    int ar_end = std::min(n - 1, bc + 18);
    int ar = bc + 1;
    for (int i = bc + 1; i <= ar_end; ++i)
        if (all[i].l < all[ar].l) ar = i;
    double drop = all[bc].h > 0 ? (all[bc].h - all[ar].l) / all[bc].h : 0;
    rd.bc = all[bc].h;
    rd.bc_i = bc;
    rd.ar = all[ar].l;
    rd.ar_i = ar;
    rd.mid = (rd.bc + rd.ar) / 2.0;
    int score = 20;
    if (all[bc].v >= avg_vol * 1.4) score += 8;
    int psy = -1;
    for (int i = std::max(from, bc - 8); i < bc; ++i) {
        if (all[i].c >= all[i].o) continue;
        if (psy < 0 || all[i].v > all[psy].v) psy = i;
    }
    if (psy >= 0 && avg_vol > 0 && all[psy].v >= avg_vol * 1.3) {
        rd.psy_i = psy;
        score += 6;
    }
    if (drop < 0.012) {
        rd.phase = "buying climax";
        rd.confidence = std::min(score, 35);
        rd.easy = easy_pattern(all);
        rd.note = "high is in. The automatic reaction is not deep enough for a range.";
        return rd;
    }
    // A BTC distribution on this chart is a range, not a one-percent dip.
    if (drop < 0.03) {
        rd.phase = "automatic reaction";
        rd.confidence = std::min(score + 10, 39);
        rd.easy = easy_pattern(all);
        rd.note = "there is a high and a drop. The range is under 3%, so this is not the schematic yet.";
        return rd;
    }
    score += 15;
    rd.phase = "automatic reaction";
    rd.note = "buying climax then a drop. Waiting for a test of that high.";

    for (int i = ar + wing; i < n - wing; ++i) {
        if (!swing_high(all, i, wing)) continue;
        if (all[i].h >= rd.bc * 0.994 && all[i].h <= rd.bc * 1.003 && all[i].c <= rd.bc) {
            rd.st_i = i;
        }
    }
    for (int i = ar + 1; i < n; ++i) {
        if (all[i].h > rd.bc * 1.001 && all[i].c < rd.bc) rd.utad_i = i;
    }
    int after = rd.ar_i;
    if (rd.st_i > after) after = rd.st_i;
    if (rd.utad_i > after) after = rd.utad_i;
    for (int i = after + 1; i < n; ++i) {
        if (all[i].c < rd.mid) rd.sow_i = i;
    }
    if (rd.sow_i >= 0) {
        for (int i = rd.sow_i + wing; i < n - wing; ++i) {
            if (!swing_high(all, i, wing)) continue;
            if (all[i].h < rd.mid) rd.lpsy_i = i;
        }
    }
    if (rd.st_i >= 0) {
        score += 15;
        rd.phase = "secondary test";
        rd.note = "price tested the buying-climax high and did not hold above it.";
    }
    if (rd.utad_i >= 0) {
        score += 20;
        rd.phase = "upthrust";
        rd.note = "upthrust after distribution: a poke above the high, close back inside.";
        if (avg_vol > 0 && all[rd.utad_i].v < all[bc].v) score += 5;
    }
    if (rd.sow_i >= 0 && (rd.st_i >= 0 || rd.utad_i >= 0)) {
        score += 15;
        rd.phase = "sign of weakness";
        rd.note = "sign of weakness: closes are back through the middle of the range.";
        if (all[rd.sow_i].c < rd.ar) {
            score += 5;
            rd.note = "sign of weakness: a close through the range low.";
        }
    }
    if (rd.lpsy_i >= 0) {
        score += 12;
        rd.phase = "last point of supply";
        rd.note = "last point of supply: the rally failed under the middle of the range.";
    }
    bool broke = all.back().c < rd.ar && (rd.utad_i >= 0 || rd.st_i >= 0 || rd.sow_i >= 0);
    if (broke) {
        score += 10;
        rd.phase = "markdown";
        rd.note = "markdown: the range low broke after the distribution.";
    }
    rd.confidence = std::min(score, 100);
    if (rd.confidence < 40 && rd.phase != "buying climax") {
        rd.phase = "no distribution";
        rd.note = "pieces of a range are here. Not enough of the schematic to call it.";
    }
    rd.easy = easy_pattern(all);
    return rd;
}

static void write_status(const std::string& iv, const std::vector<Candle>& cs, const Read& rd, const std::string& err) {
    ensure_dir();
    json j;
    j["app"] = "bladeRunner";
    j["coin"] = "BTC";
    j["interval"] = iv;
    j["updated"] = now_utc();
    j["bars"] = static_cast<int>(cs.size());
    j["phase"] = rd.phase;
    j["confidence"] = rd.confidence;
    j["easy"] = rd.easy;
    j["note"] = err.empty() ? rd.note : err;
    j["bc"] = rd.bc;
    j["ar"] = rd.ar;
    j["mid"] = rd.mid;
    j["last_t"] = cs.empty() ? 0 : cs.back().t;
    j["last_c"] = cs.empty() ? 0 : cs.back().c;
    j["sends_orders"] = false;
    std::ofstream out(status_path(), std::ios::trunc);
    out << j.dump(2) << "\n";
}

static int self_check() {
    auto add = [](std::vector<Candle>& cs, double o, double h, double l, double c, double v) {
        Candle x;
        x.t = (static_cast<long long>(cs.size()) + 1) * 3600000LL;
        x.o = o; x.h = h; x.l = l; x.c = c; x.v = v;
        cs.push_back(x);
    };
    std::vector<Candle> up;
    double px = 100;
    for (int i = 0; i < 60; ++i) {
        double n = px + 1.0;
        add(up, px, n + 0.1, px - 0.1, n, 10);
        px = n;
    }
    Read flat = read_distribution(up);
    if (flat.phase != "no distribution" && flat.phase != "buying climax") {
        fprintf(stderr, "uptrend misread as %s\n", flat.phase.c_str());
        return 1;
    }

    std::vector<Candle> cs;
    px = 100;
    for (int i = 0; i < 28; ++i) {
        double n = px + 0.8;
        add(cs, px, n + 0.15, px - 0.15, n, 100);
        px = n;
    }
    add(cs, px, 140, px - 1, 133, 500);           // BC
    add(cs, 133, 134, 128, 129, 180);
    add(cs, 129, 130, 124, 125, 160);
    add(cs, 125, 126, 120, 121, 150);
    add(cs, 121, 122, 117, 118, 200);             // AR
    add(cs, 118, 124, 117.5, 123, 90);
    add(cs, 123, 128, 122, 127, 80);
    add(cs, 127, 132, 126, 131, 70);
    add(cs, 131, 139.3, 130, 134, 110);           // ST near the high
    add(cs, 134, 136, 130, 131, 70);
    add(cs, 131, 133, 128, 129, 60);
    add(cs, 129, 131, 127, 130, 55);
    add(cs, 130, 134, 129, 133, 60);
    add(cs, 133, 143, 131, 132, 170);             // UTAD
    add(cs, 132, 134, 126, 127, 140);
    add(cs, 127, 128, 122, 123, 190);             // through the middle
    add(cs, 123, 125, 121, 124, 70);
    add(cs, 124, 127.2, 123, 125, 60);            // LPSY under the middle
    add(cs, 125, 126, 122, 123, 55);
    add(cs, 123, 124, 116, 117, 80);
    add(cs, 117, 118, 108, 110, 220);             // markdown
    // pad the right side so the last swings have a wing
    add(cs, 110, 112, 107, 109, 90);
    add(cs, 109, 111, 106, 108, 80);
    add(cs, 108, 110, 105, 107, 70);
    Read got = read_distribution(cs);
    if (got.bc_i < 0 || got.ar_i < 0 || got.utad_i < 0) {
        fprintf(stderr, "fixture missed bc/ar/utad phase=%s note=%s\n",
                got.phase.c_str(), got.note.c_str());
        return 1;
    }
    if (got.phase != "markdown" && got.phase != "last point of supply"
        && got.phase != "upthrust" && got.phase != "sign of weakness") {
        fprintf(stderr, "fixture phase %s\n", got.phase.c_str());
        return 1;
    }
    if (got.confidence < 40) {
        fprintf(stderr, "fixture confidence %d\n", got.confidence);
        return 1;
    }

    std::vector<Candle> top;
    auto hump = [&](double peak) {
        add(top, peak - 4, peak - 2, peak - 5, peak - 3, 10);
        add(top, peak - 3, peak - 1, peak - 4, peak - 1, 10);
        add(top, peak - 1, peak, peak - 2, peak - 0.4, 10);
        add(top, peak - 0.4, peak - 1, peak - 3, peak - 2, 10);
        add(top, peak - 2, peak - 1.5, peak - 4, peak - 3, 10);
    };
    for (int i = 0; i < 8; ++i) add(top, 90, 92, 89, 91, 10);
    hump(100);
    for (int i = 0; i < 4; ++i) add(top, 95, 96, 94, 94.5, 10);
    hump(100.1);
    for (int i = 0; i < 6; ++i) add(top, 93, 94, 91, 92, 10);
    if (easy_pattern(top) != "double top") {
        fprintf(stderr, "double top read as '%s'\n", easy_pattern(top).c_str());
        return 1;
    }
    printf("bladeRunner check ok  %s  %d\n", got.phase.c_str(), got.confidence);
    return 0;
}

static unsigned long rgb(Display* dpy, Colormap cm, int r, int g, int b) {
    XColor c{};
    c.red = static_cast<unsigned short>(r * 257);
    c.green = static_cast<unsigned short>(g * 257);
    c.blue = static_cast<unsigned short>(b * 257);
    c.flags = DoRed | DoGreen | DoBlue;
    XAllocColor(dpy, cm, &c);
    return c.pixel;
}

static int x_ignore(Display*, XErrorEvent*) { return 0; }
static int x_die(Display*) { return 0; }

int main(int argc, char** argv) {
    std::string iv = "1h";
    bool dump = false;
    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        if (a == "--check") return self_check();
        if (a == "--dump") dump = true;
        else if (a == "--iv" && i + 1 < argc) iv = argv[++i];
        else if (a == "--help") {
            printf("bladeRunner — BTC chart listener. Records candles. Sends no order.\n"
                   "  --iv 15m|1h|4h    default 1h\n"
                   "  --dump            print the read and record, no window\n"
                   "  --check           synthetic Wyckoff and double top\n");
            return 0;
        }
    }
    if (!iv_ok(iv)) iv = "1h";

    auto run_once = [&](std::vector<Candle>& candles, Read& rd, std::string& err) {
        auto fresh = fetch_btc(iv, err);
        if (!fresh.empty()) candles = merge_tape(iv, fresh);
        else if (candles.empty()) candles = load_tape(tape_path(iv));
        rd = read_distribution(candles);
        write_status(iv, candles, rd, err);
    };

    if (dump) {
        std::vector<Candle> candles;
        Read rd;
        std::string err;
        run_once(candles, rd, err);
        printf("BTC %s  bars %zu  %s  %d%%\n", iv.c_str(), candles.size(),
               rd.phase.c_str(), rd.confidence);
        if (!rd.easy.empty()) printf("easy  %s\n", rd.easy.c_str());
        printf("%s\n", err.empty() ? rd.note.c_str() : err.c_str());
        if (rd.bc > 0) printf("BC %.1f   AR %.1f   mid %.1f\n", rd.bc, rd.ar, rd.mid);
        return candles.empty() ? 1 : 0;
    }

    Display* dpy = XOpenDisplay(nullptr);
    if (!dpy) {
        fprintf(stderr, "no DISPLAY\n");
        return 1;
    }
    XSetErrorHandler(x_ignore);
    XSetIOErrorHandler(x_die);
    int scr = DefaultScreen(dpy);
    Colormap cm = DefaultColormap(dpy, scr);
    unsigned long bg = rgb(dpy, cm, 8, 22, 14);
    unsigned long panel = rgb(dpy, cm, 14, 36, 22);
    unsigned long border = rgb(dpy, cm, 70, 160, 90);
    unsigned long textc = rgb(dpy, cm, 230, 255, 235);
    unsigned long muted = rgb(dpy, cm, 140, 190, 150);
    unsigned long gold = rgb(dpy, cm, 255, 210, 40);
    unsigned long rose = rgb(dpy, cm, 255, 90, 110);
    unsigned long green = rgb(dpy, cm, 40, 220, 120);
    unsigned long white = rgb(dpy, cm, 255, 255, 255);
    unsigned long grid = rgb(dpy, cm, 28, 64, 40);

    int W = 1180, H = 720;
    Window win = XCreateSimpleWindow(dpy, RootWindow(dpy, scr), 80, 40, W, H, 1, gold, bg);
    XStoreName(dpy, win, "rimBaud // BLADE RUNNER");
    XSizeHints hints{};
    hints.flags = PMinSize;
    hints.min_width = 860;
    hints.min_height = 520;
    XSetWMNormalHints(dpy, win, &hints);
    Atom wm_delete = XInternAtom(dpy, "WM_DELETE_WINDOW", False);
    XSetWMProtocols(dpy, win, &wm_delete, 1);
    XSelectInput(dpy, win, ExposureMask | StructureNotifyMask | ButtonPressMask | KeyPressMask);
    XMapWindow(dpy, win);
    GC gc = XCreateGC(dpy, win, 0, nullptr);
    XFontStruct* fs = XLoadQueryFont(dpy, "9x15");
    if (!fs) fs = XLoadQueryFont(dpy, "fixed");
    if (fs) XSetFont(dpy, gc, fs->fid);

    auto fill = [&](unsigned long c, Rect r) {
        if (r.w <= 0 || r.h <= 0) return;
        XSetForeground(dpy, gc, c);
        XFillRectangle(dpy, win, gc, r.x, r.y, r.w, r.h);
    };
    auto stroke = [&](unsigned long c, Rect r) {
        XSetForeground(dpy, gc, c);
        XDrawRectangle(dpy, win, gc, r.x, r.y, std::max(0, r.w - 1), std::max(0, r.h - 1));
    };
    auto txt = [&](unsigned long c, int x, int y, const std::string& s) {
        auto a = ascii(s);
        if (a.empty()) return;
        XSetForeground(dpy, gc, c);
        XDrawString(dpy, win, gc, x, y, a.c_str(), static_cast<int>(a.size()));
    };
    auto hline = [&](unsigned long c, Rect plot, double px, double lo, double hi) {
        if (hi <= lo || px <= 0) return;
        int y = plot.y + static_cast<int>((hi - px) / (hi - lo) * plot.h);
        if (y < plot.y || y > plot.y + plot.h) return;
        XSetForeground(dpy, gc, c);
        XDrawLine(dpy, win, gc, plot.x, y, plot.x + plot.w, y);
    };

    std::vector<Candle> candles;
    Read rd;
    std::string err;
    const char* IVS[] = {"15m", "1h", "4h"};
    Rect iv_r[3]{};
    Rect close_r{};
    int zoom_n = 0;
    double last_fetch = 0;
    bool quit = false;

    auto nowm = []() {
        timespec ts{};
        clock_gettime(CLOCK_MONOTONIC, &ts);
        return ts.tv_sec + ts.tv_nsec / 1e9;
    };

    auto paint = [&]() {
        if (W < 100 || H < 100) return;
        fill(bg, {0, 0, W, H});
        txt(gold, 14, 22, "rimBaud  //  BLADE RUNNER");
        txt(muted, 280, 22, "BTC-USDT   Binance   records the tape   sends no order");
        close_r = {W - 78, 8, 64, 22};
        fill(rgb(dpy, cm, 48, 16, 16), close_r);
        stroke(rose, close_r);
        txt(rose, close_r.x + 10, close_r.y + 16, "CLOSE");
        int ix = 14;
        for (int i = 0; i < 3; ++i) {
            iv_r[i] = {ix, 36, 54, 22};
            bool on = iv == IVS[i];
            fill(on ? panel : bg, iv_r[i]);
            stroke(on ? gold : border, iv_r[i]);
            txt(on ? gold : textc, iv_r[i].x + 12, iv_r[i].y + 16, IVS[i]);
            ix += 62;
        }
        std::string head = rd.phase;
        if (rd.confidence > 0) head += "   " + std::to_string(rd.confidence) + "%";
        txt(rd.confidence >= 40 ? gold : textc, 220, 52, head);
        if (!rd.easy.empty()) txt(white, 560, 52, "also  " + rd.easy);

        int rail = 300;
        Rect plot{16, 78, W - rail - 28, H - 110};
        fill(panel, {plot.x, plot.y, plot.w, plot.h});
        stroke(border, plot);

        int n = static_cast<int>(candles.size());
        int vis = n;
        int left = 0;
        if (zoom_n >= 16 && zoom_n < n) {
            vis = zoom_n;
            left = n - vis;
        }
        if (vis <= 1) {
            txt(muted, plot.x + 16, plot.y + 28, err.empty() ? "listening for BTC" : err);
        } else {
            double lo = candles[left].l, hi = candles[left].h;
            for (int i = left; i < left + vis; ++i) {
                lo = std::min(lo, candles[i].l);
                hi = std::max(hi, candles[i].h);
            }
            double pad = (hi - lo) * 0.06;
            if (pad <= 0) pad = hi * 0.01;
            lo -= pad;
            hi += pad;
            for (int g = 1; g <= 3; ++g) {
                int y = plot.y + plot.h * g / 4;
                XSetForeground(dpy, gc, grid);
                XDrawLine(dpy, win, gc, plot.x, y, plot.x + plot.w, y);
            }
            if (rd.bc > 0) {
                hline(gold, plot, rd.bc, lo, hi);
                hline(rose, plot, rd.ar, lo, hi);
                hline(muted, plot, rd.mid, lo, hi);
            }
            double cw = std::max(2.0, static_cast<double>(plot.w) / vis);
            for (int i = 0; i < vis; ++i) {
                const Candle& c = candles[left + i];
                auto py = [&](double px) {
                    return plot.y + static_cast<int>((hi - px) / (hi - lo) * plot.h);
                };
                int x = plot.x + static_cast<int>(i * cw);
                unsigned long col = c.c >= c.o ? green : rose;
                XSetForeground(dpy, gc, col);
                XDrawLine(dpy, win, gc, x + static_cast<int>(cw / 2), py(c.h), x + static_cast<int>(cw / 2), py(c.l));
                int y1 = py(c.o), y2 = py(c.c);
                if (y1 > y2) std::swap(y1, y2);
                int bh = std::max(1, y2 - y1);
                XFillRectangle(dpy, win, gc, x + 1, y1, std::max(1, static_cast<int>(cw) - 2), bh);
            }
            auto tag = [&](int idx, const char* name, unsigned long col) {
                if (idx < left || idx >= left + vis) return;
                int i = idx - left;
                int x = plot.x + static_cast<int>(i * cw);
                int y = plot.y + 14;
                txt(col, std::min(plot.x + plot.w - 46, std::max(plot.x + 2, x - 8)), y, name);
            };
            tag(rd.psy_i, "PSY", muted);
            tag(rd.bc_i, "BC", gold);
            tag(rd.ar_i, "AR", rose);
            tag(rd.st_i, "ST", white);
            tag(rd.utad_i, "UTAD", gold);
            tag(rd.sow_i, "SOW", rose);
            tag(rd.lpsy_i, "LPSY", white);
            char pxr[64];
            snprintf(pxr, sizeof(pxr), "%.0f", hi);
            txt(muted, plot.x + plot.w - 70, plot.y + 14, pxr);
            snprintf(pxr, sizeof(pxr), "%.0f", lo);
            txt(muted, plot.x + plot.w - 70, plot.y + plot.h - 8, pxr);
        }

        Rect side{W - rail + 8, 78, rail - 22, H - 110};
        fill(panel, side);
        stroke(border, side);
        int y = side.y + 22;
        txt(gold, side.x + 12, y, "WYCKOFF DISTRIBUTION");
        y += 22;
        txt(muted, side.x + 12, y, "BTC only. Alts follow this tape.");
        y += 28;
        txt(textc, side.x + 12, y, rd.phase);
        y += 20;
        if (rd.confidence > 0) {
            txt(gold, side.x + 12, y, std::to_string(rd.confidence) + "% of the schematic");
            y += 20;
        }
        std::string note = err.empty() ? rd.note : err;
        for (size_t p = 0; p < note.size() && y < side.y + side.h - 160; ) {
            txt(textc, side.x + 12, y, note.substr(p, 32));
            p += 32;
            y += 16;
        }
        y += 12;
        txt(muted, side.x + 12, y, "BC buying climax"); y += 16;
        txt(muted, side.x + 12, y, "AR automatic reaction"); y += 16;
        txt(muted, side.x + 12, y, "ST secondary test"); y += 16;
        txt(muted, side.x + 12, y, "UTAD upthrust"); y += 16;
        txt(muted, side.x + 12, y, "SOW sign of weakness"); y += 16;
        txt(muted, side.x + 12, y, "LPSY last supply"); y += 22;
        if (rd.bc > 0) {
            char line[80];
            snprintf(line, sizeof(line), "BC %.0f", rd.bc);
            txt(gold, side.x + 12, y, line); y += 16;
            snprintf(line, sizeof(line), "AR %.0f", rd.ar);
            txt(rose, side.x + 12, y, line); y += 16;
            snprintf(line, sizeof(line), "mid %.0f", rd.mid);
            txt(muted, side.x + 12, y, line); y += 20;
        }
        if (!rd.easy.empty()) {
            txt(white, side.x + 12, y, "easy  " + rd.easy);
            y += 20;
        }
        txt(muted, side.x + 12, y, "bars " + std::to_string(candles.size()));
        y += 16;
        if (!candles.empty()) txt(muted, side.x + 12, y, utc_stamp(candles.back().t));
        txt(muted, 16, H - 16, "leave this window open — it keeps recording BTC");
    };

    run_once(candles, rd, err);
    last_fetch = nowm();
    paint();

    while (!quit) {
        while (XPending(dpy)) {
            XEvent e;
            XNextEvent(dpy, &e);
            if (e.type == ConfigureNotify) {
                W = e.xconfigure.width;
                H = e.xconfigure.height;
                paint();
            } else if (e.type == Expose && e.xexpose.count == 0) {
                paint();
            } else if (e.type == KeyPress) {
                KeySym ks = XLookupKeysym(&e.xkey, 0);
                if (ks == XK_Escape || ks == XK_q) quit = true;
                else if (ks == XK_r) {
                    run_once(candles, rd, err);
                    last_fetch = nowm();
                    paint();
                }
            } else if (e.type == ButtonPress) {
                int x = e.xbutton.x, y = e.xbutton.y;
                auto in = [](Rect r, int x, int y) {
                    return x >= r.x && y >= r.y && x < r.x + r.w && y < r.y + r.h;
                };
                if (e.xbutton.button == 1 && in(close_r, x, y)) quit = true;
                for (int i = 0; i < 3; ++i) {
                    if (e.xbutton.button == 1 && in(iv_r[i], x, y) && iv != IVS[i]) {
                        iv = IVS[i];
                        zoom_n = 0;
                        candles.clear();
                        run_once(candles, rd, err);
                        last_fetch = nowm();
                        paint();
                    }
                }
                if (e.xbutton.button == 4 || e.xbutton.button == 5) {
                    int n = static_cast<int>(candles.size());
                    int vis = zoom_n >= 16 && zoom_n < n ? zoom_n : n;
                    if (n >= 16) {
                        int nvis = vis;
                        if (e.xbutton.button == 4) nvis = std::max(16, vis * 4 / 5);
                        else nvis = std::min(n, std::max(vis + 4, vis * 5 / 4));
                        zoom_n = nvis >= n ? 0 : nvis;
                        paint();
                    }
                }
            } else if (e.type == ClientMessage) {
                if (static_cast<Atom>(e.xclient.data.l[0]) == wm_delete) quit = true;
            }
        }
        if (nowm() - last_fetch > 20.0) {
            run_once(candles, rd, err);
            last_fetch = nowm();
            paint();
        }
        XFlush(dpy);
        timespec slp{0, 32 * 1000 * 1000};
        nanosleep(&slp, nullptr);
    }
    XFreeGC(dpy, gc);
    if (fs) XFreeFont(dpy, fs);
    XDestroyWindow(dpy, win);
    XCloseDisplay(dpy);
    return 0;
}
