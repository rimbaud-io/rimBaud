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

// bladeRunner. Three live BTC charts: 5m, 15m, 4h.
// A colored block is drawn on the bars where a pattern is recognized.
// Sends no order.

#include "https.hpp"

#include <nlohmann/json.hpp>

#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/keysym.h>

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <ctime>
#include <fstream>
#include <map>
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

struct Block {
    int a = 0;
    int b = 0;
    double lo = 0;
    double hi = 0;
    std::string name;
    int tone = 0; // 0 gold, 1 rose, 2 green, 3 cyan, 4 orange
};

struct Read {
    std::string phase = "no distribution";
    int confidence = 0;
    double bc = 0, ar = 0, mid = 0;
    int bc_i = -1, ar_i = -1, psy_i = -1, st_i = -1;
    int utad_i = -1, sow_i = -1, lpsy_i = -1;
    std::string note;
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
    for (char& ch : s)
        if (static_cast<unsigned char>(ch) < 32 || static_cast<unsigned char>(ch) > 126) ch = ' ';
    return s;
}

static std::string now_utc() {
    time_t sec = time(nullptr);
    struct tm tm{};
    gmtime_r(&sec, &tm);
    char buf[40];
    snprintf(buf, sizeof(buf), "%04d-%02d-%02d %02d:%02d UTC",
             tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min);
    return buf;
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
    auto path = "/api/v3/klines?symbol=BTCUSDT&interval=" + iv + "&limit=500";
    auto r = https_request("api.binance.com", 443, "GET", path);
    if (!r.error.empty()) { err = r.error; return {}; }
    if (r.status != 200) { err = "binance HTTP " + std::to_string(r.status); return {}; }
    err.clear();
    return parse_binance(r.body);
}

static void ensure_dir() {
    mkdir((repo_root() + "/conf/bladerunner").c_str(), 0755);
}

static std::vector<Candle> load_tape(const std::string& path) {
    std::vector<Candle> out;
    std::ifstream in(path);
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
    std::string path = repo_root() + "/conf/bladerunner/btc_" + iv + ".jsonl";
    std::map<long long, Candle> by_t;
    for (auto& c : load_tape(path)) by_t[c.t] = c;
    for (auto& c : fresh) if (c.t > 0) by_t[c.t] = c;
    std::vector<Candle> all;
    for (auto& kv : by_t) all.push_back(kv.second);
    if (all.size() > 4000) all.erase(all.begin(), all.end() - 4000);
    std::ofstream out(path, std::ios::trunc);
    for (auto& c : all) {
        out << "{\"t\":" << c.t << ",\"o\":" << c.o << ",\"h\":" << c.h
            << ",\"l\":" << c.l << ",\"c\":" << c.c << ",\"v\":" << c.v << "}\n";
    }
    return all;
}

static bool swing_high(const std::vector<Candle>& cs, int i, int wing) {
    if (i < wing || i + wing >= static_cast<int>(cs.size())) return false;
    if (cs[i].h <= cs[i - 1].h || cs[i].h <= cs[i + 1].h) return false;
    for (int k = 1; k <= wing; ++k)
        if (cs[i].h < cs[i - k].h || cs[i].h < cs[i + k].h) return false;
    return true;
}

static bool swing_low(const std::vector<Candle>& cs, int i, int wing) {
    if (i < wing || i + wing >= static_cast<int>(cs.size())) return false;
    if (cs[i].l >= cs[i - 1].l || cs[i].l >= cs[i + 1].l) return false;
    for (int k = 1; k <= wing; ++k)
        if (cs[i].l > cs[i - k].l || cs[i].l > cs[i + k].l) return false;
    return true;
}

static std::vector<int> swings(const std::vector<Candle>& cs, int from, int to, int wing, bool highs) {
    std::vector<int> ix;
    int n = static_cast<int>(cs.size());
    if (from < 0) from = 0;
    if (to > n) to = n;
    for (int i = from; i < to; ++i)
        if (highs ? swing_high(cs, i, wing) : swing_low(cs, i, wing)) ix.push_back(i);
    return ix;
}

static Read read_distribution(const std::vector<Candle>& all) {
    Read rd;
    int n = static_cast<int>(all.size());
    if (n < 48) {
        rd.note = "need 48 bars";
        return rd;
    }
    int from = std::max(0, n - 160);
    const int wing = 2;
    int bc = -1;
    for (int i = from + wing; i < n - 6; ++i) {
        if (!swing_high(all, i, wing)) continue;
        if (bc < 0) { bc = i; continue; }
        if (all[i].h > all[bc].h && all[i].c <= all[bc].h) continue;
        if (all[i].h >= all[bc].h) bc = i;
    }
    if (bc < 0) { rd.note = "no buying climax"; return rd; }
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
    if (rise < 0.02) { rd.note = "no advance into the high"; return rd; }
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
    for (int i = std::max(from, bc - 8); i < bc; ++i) {
        if (all[i].c >= all[i].o) continue;
        if (rd.psy_i < 0 || all[i].v > all[rd.psy_i].v) rd.psy_i = i;
    }
    if (rd.psy_i >= 0 && avg_vol > 0 && all[rd.psy_i].v >= avg_vol * 1.3) score += 6;
    if (drop < 0.03) {
        rd.phase = drop < 0.012 ? "buying climax" : "automatic reaction";
        rd.confidence = std::min(score + (drop < 0.012 ? 0 : 10), 39);
        rd.note = "range under 3%";
        return rd;
    }
    score += 15;
    rd.phase = "automatic reaction";
    for (int i = ar + wing; i < n - wing; ++i) {
        if (!swing_high(all, i, wing)) continue;
        if (all[i].h >= rd.bc * 0.994 && all[i].h <= rd.bc * 1.003 && all[i].c <= rd.bc)
            rd.st_i = i;
    }
    for (int i = ar + 1; i < n; ++i)
        if (all[i].h > rd.bc * 1.001 && all[i].c < rd.bc) rd.utad_i = i;
    int after = std::max(rd.ar_i, std::max(rd.st_i, rd.utad_i));
    for (int i = after + 1; i < n; ++i)
        if (all[i].c < rd.mid) rd.sow_i = i;
    if (rd.sow_i >= 0) {
        for (int i = rd.sow_i + wing; i < n - wing; ++i) {
            if (!swing_high(all, i, wing)) continue;
            if (all[i].h < rd.mid) rd.lpsy_i = i;
        }
    }
    if (rd.st_i >= 0) { score += 15; rd.phase = "secondary test"; }
    if (rd.utad_i >= 0) {
        score += 20;
        rd.phase = "upthrust";
        if (avg_vol > 0 && all[rd.utad_i].v < all[bc].v) score += 5;
    }
    if (rd.sow_i >= 0 && (rd.st_i >= 0 || rd.utad_i >= 0)) {
        score += 15;
        rd.phase = "sign of weakness";
        if (all[rd.sow_i].c < rd.ar) score += 5;
    }
    if (rd.lpsy_i >= 0) { score += 12; rd.phase = "last point of supply"; }
    if (all.back().c < rd.ar && (rd.utad_i >= 0 || rd.st_i >= 0 || rd.sow_i >= 0)) {
        score += 10;
        rd.phase = "markdown";
    }
    rd.confidence = std::min(score, 100);
    if (rd.confidence < 40) rd.phase = "no distribution";
    rd.note = rd.phase;
    return rd;
}

static void span_prices(const std::vector<Candle>& cs, int a, int b, double& lo, double& hi) {
    lo = cs[a].l;
    hi = cs[a].h;
    for (int i = a; i <= b; ++i) {
        lo = std::min(lo, cs[i].l);
        hi = std::max(hi, cs[i].h);
    }
}

static std::vector<Block> pattern_blocks(const std::vector<Candle>& cs, Read* out_rd) {
    std::vector<Block> blocks;
    Read rd = read_distribution(cs);
    if (out_rd) *out_rd = rd;
    int n = static_cast<int>(cs.size());
    if (n < 20) return blocks;
    if (rd.confidence >= 40 && rd.bc_i >= 0 && rd.ar_i >= 0) {
        Block b;
        b.a = rd.psy_i >= 0 ? rd.psy_i : rd.bc_i;
        b.b = n - 1;
        span_prices(cs, b.a, b.b, b.lo, b.hi);
        b.name = "Wyckoff " + rd.phase;
        b.tone = 0;
        blocks.push_back(b);
    }
    int from = std::max(0, n - 80);
    auto highs = swings(cs, from, n, 2, true);
    auto lows = swings(cs, from, n, 2, false);
    bool named = !blocks.empty();
    if (highs.size() >= 2) {
        int a = highs[highs.size() - 2];
        int b = highs[highs.size() - 1];
        double ha = cs[a].h, hb = cs[b].h;
        double near = std::min(ha, hb);
        double trough = cs[a].l;
        for (int i = a; i <= b; ++i) trough = std::min(trough, cs[i].l);
        if (near > 0 && std::fabs(ha - hb) / near <= 0.004
            && (near - trough) / near >= 0.012 && cs.back().c < trough) {
            Block blk;
            blk.a = a;
            blk.b = n - 1;
            span_prices(cs, blk.a, blk.b, blk.lo, blk.hi);
            blk.name = "double top";
            blk.tone = 1;
            blocks.push_back(blk);
            named = true;
        }
    }
    if (!named && highs.size() >= 3 && lows.size() >= 3) {
        int h0 = highs[highs.size() - 3], h1 = highs[highs.size() - 2], h2 = highs[highs.size() - 1];
        int l0 = lows[lows.size() - 3], l1 = lows[lows.size() - 2], l2 = lows[lows.size() - 1];
        bool lower = cs[h0].h > cs[h1].h * 1.0015 && cs[h1].h > cs[h2].h * 1.0015
            && cs[l0].l > cs[l1].l && cs[l1].l > cs[l2].l;
        bool higher = cs[h2].h > cs[h1].h * 1.0015 && cs[h1].h > cs[h0].h * 1.0015
            && cs[l2].l > cs[l1].l && cs[l1].l > cs[l0].l;
        if (lower || higher) {
            Block blk;
            blk.a = lower ? h0 : h0;
            blk.b = std::max(h2, l2);
            span_prices(cs, blk.a, blk.b, blk.lo, blk.hi);
            blk.name = lower ? "lower highs" : "higher highs";
            blk.tone = lower ? 4 : 2;
            blocks.push_back(blk);
            named = true;
        }
    }
    if (!named) {
        int box = std::min(n, 36);
        double hi = cs[n - box].h, lo = cs[n - box].l;
        for (int i = n - box; i < n; ++i) {
            hi = std::max(hi, cs[i].h);
            lo = std::min(lo, cs[i].l);
        }
        double mid = (hi + lo) / 2.0;
        if (mid > 0 && (hi - lo) / mid < 0.018) {
            Block blk;
            blk.a = n - box;
            blk.b = n - 1;
            blk.lo = lo;
            blk.hi = hi;
            blk.name = "tight range";
            blk.tone = 3;
            blocks.push_back(blk);
        }
    }
    return blocks;
}

static int self_check() {
    auto add = [](std::vector<Candle>& cs, double o, double h, double l, double c, double v) {
        Candle x;
        x.t = (static_cast<long long>(cs.size()) + 1) * 3600000LL;
        x.o = o; x.h = h; x.l = l; x.c = c; x.v = v;
        cs.push_back(x);
    };
    std::vector<Candle> cs;
    double px = 100;
    for (int i = 0; i < 28; ++i) {
        double n = px + 0.8;
        add(cs, px, n + 0.15, px - 0.15, n, 100);
        px = n;
    }
    add(cs, px, 140, px - 1, 133, 500);
    add(cs, 133, 134, 128, 129, 180);
    add(cs, 129, 130, 124, 125, 160);
    add(cs, 125, 126, 120, 121, 150);
    add(cs, 121, 122, 117, 118, 200);
    add(cs, 118, 124, 117.5, 123, 90);
    add(cs, 123, 128, 122, 127, 80);
    add(cs, 127, 132, 126, 131, 70);
    add(cs, 131, 139.3, 130, 134, 110);
    add(cs, 134, 136, 130, 131, 70);
    add(cs, 131, 133, 128, 129, 60);
    add(cs, 129, 131, 127, 130, 55);
    add(cs, 130, 134, 129, 133, 60);
    add(cs, 133, 143, 131, 132, 170);
    add(cs, 132, 134, 126, 127, 140);
    add(cs, 127, 128, 122, 123, 190);
    add(cs, 123, 125, 121, 124, 70);
    add(cs, 124, 127.2, 123, 125, 60);
    add(cs, 125, 126, 122, 123, 55);
    add(cs, 123, 124, 116, 117, 80);
    add(cs, 117, 118, 108, 110, 220);
    add(cs, 110, 112, 107, 109, 90);
    add(cs, 109, 111, 106, 108, 80);
    add(cs, 108, 110, 105, 107, 70);
    Read rd;
    auto blocks = pattern_blocks(cs, &rd);
    bool gold = false;
    for (auto& b : blocks)
        if (b.tone == 0 && b.name.find("Wyckoff") == 0) gold = true;
    if (!gold || rd.confidence < 40) {
        fprintf(stderr, "fixture phase %s %d blocks %zu\n",
                rd.phase.c_str(), rd.confidence, blocks.size());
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
    auto tops = pattern_blocks(top, nullptr);
    bool rose = false;
    for (auto& b : tops) if (b.name == "double top") rose = true;
    if (!rose) {
        fprintf(stderr, "double top missing\n");
        return 1;
    }
    printf("bladeRunner check ok  %s\n", rd.phase.c_str());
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

struct Pane {
    const char* iv = "";
    std::vector<Candle> candles;
    std::vector<Block> blocks;
    Read rd;
    std::string err;
    int zoom_n = 0;
    Rect plot;
};

int main(int argc, char** argv) {
    bool dump = false;
    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        if (a == "--check") return self_check();
        if (a == "--dump") dump = true;
        else if (a == "--help") {
            printf("bladeRunner — live BTC 5m, 15m, and 4h.\n"
                   "Colored blocks mark the pattern on each chart. Sends no order.\n"
                   "  --dump    print the three reads, no window\n"
                   "  --check   synthetic distribution and double top\n");
            return 0;
        }
    }

    Pane panes[3];
    panes[0].iv = "5m";
    panes[1].iv = "15m";
    panes[2].iv = "4h";

    auto refresh = [&]() {
        json status;
        status["app"] = "bladeRunner";
        status["coin"] = "BTC";
        status["updated"] = now_utc();
        status["sends_orders"] = false;
        status["panes"] = json::array();
        for (auto& p : panes) {
            auto fresh = fetch_btc(p.iv, p.err);
            if (!fresh.empty()) p.candles = merge_tape(p.iv, fresh);
            else if (p.candles.empty())
                p.candles = load_tape(repo_root() + "/conf/bladerunner/btc_" + p.iv + ".jsonl");
            p.blocks = pattern_blocks(p.candles, &p.rd);
            json row;
            row["iv"] = p.iv;
            row["bars"] = static_cast<int>(p.candles.size());
            row["phase"] = p.rd.phase;
            row["confidence"] = p.rd.confidence;
            row["patterns"] = json::array();
            for (auto& b : p.blocks) row["patterns"].push_back(b.name);
            if (!p.err.empty()) row["error"] = p.err;
            status["panes"].push_back(row);
        }
        ensure_dir();
        std::ofstream out(repo_root() + "/conf/bladerunner/status.json", std::ios::trunc);
        out << status.dump(2) << "\n";
    };

    if (dump) {
        refresh();
        for (auto& p : panes) {
            printf("BTC %s  bars %zu  %s %d%%", p.iv, p.candles.size(),
                   p.rd.phase.c_str(), p.rd.confidence);
            for (auto& b : p.blocks) printf("  [%s]", b.name.c_str());
            if (!p.err.empty()) printf("  %s", p.err.c_str());
            printf("\n");
        }
        bool any = false;
        for (auto& p : panes) if (!p.candles.empty()) any = true;
        return any ? 0 : 1;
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
    unsigned long panel = rgb(dpy, cm, 12, 32, 20);
    unsigned long border = rgb(dpy, cm, 70, 160, 90);
    unsigned long textc = rgb(dpy, cm, 230, 255, 235);
    unsigned long muted = rgb(dpy, cm, 140, 190, 150);
    unsigned long gold = rgb(dpy, cm, 255, 210, 40);
    unsigned long rose = rgb(dpy, cm, 255, 90, 110);
    unsigned long green = rgb(dpy, cm, 40, 220, 120);
    unsigned long cyan = rgb(dpy, cm, 120, 220, 255);
    unsigned long orange = rgb(dpy, cm, 255, 150, 40);
    unsigned long white = rgb(dpy, cm, 255, 255, 255);
    unsigned long grid = rgb(dpy, cm, 28, 64, 40);
    unsigned long tone_edge[5] = {gold, rose, green, cyan, orange};
    unsigned long tone_fill[5] = {
        rgb(dpy, cm, 48, 40, 10),
        rgb(dpy, cm, 52, 16, 22),
        rgb(dpy, cm, 10, 42, 20),
        rgb(dpy, cm, 10, 32, 42),
        rgb(dpy, cm, 52, 30, 8),
    };

    int W = 1200, H = 900;
    Window win = XCreateSimpleWindow(dpy, RootWindow(dpy, scr), 40, 30, W, H, 1, gold, bg);
    XStoreName(dpy, win, "rimBaud // BLADE RUNNER");
    XSizeHints hints{};
    hints.flags = PMinSize;
    hints.min_width = 900;
    hints.min_height = 640;
    XSetWMNormalHints(dpy, win, &hints);
    Atom wm_delete = XInternAtom(dpy, "WM_DELETE_WINDOW", False);
    XSetWMProtocols(dpy, win, &wm_delete, 1);
    XSelectInput(dpy, win, ExposureMask | StructureNotifyMask | ButtonPressMask | KeyPressMask);
    XMapWindow(dpy, win);
    GC gc = XCreateGC(dpy, win, 0, nullptr);
    XFontStruct* fs = XLoadQueryFont(dpy, "9x15");
    if (!fs) fs = XLoadQueryFont(dpy, "fixed");
    if (fs) XSetFont(dpy, gc, fs->fid);
    Pixmap buf = 0;
    int buf_w = 0, buf_h = 0;

    auto ensure_buf = [&]() {
        if (buf && buf_w == W && buf_h == H) return;
        if (buf) XFreePixmap(dpy, buf);
        buf = XCreatePixmap(dpy, win, std::max(W, 1), std::max(H, 1), DefaultDepth(dpy, scr));
        buf_w = W;
        buf_h = H;
    };
    auto fill = [&](unsigned long c, Rect r) {
        if (r.w <= 0 || r.h <= 0) return;
        XSetForeground(dpy, gc, c);
        XFillRectangle(dpy, buf, gc, r.x, r.y, r.w, r.h);
    };
    auto stroke = [&](unsigned long c, Rect r) {
        if (r.w <= 1 || r.h <= 1) return;
        XSetForeground(dpy, gc, c);
        XDrawRectangle(dpy, buf, gc, r.x, r.y, r.w - 1, r.h - 1);
    };
    auto txt = [&](unsigned long c, int x, int y, const std::string& s) {
        auto a = ascii(s);
        if (a.empty()) return;
        XSetForeground(dpy, gc, c);
        XDrawString(dpy, buf, gc, x, y, a.c_str(), static_cast<int>(a.size()));
    };

    Rect close_r{};
    bool quit = false;
    double last_fetch = 0;
    auto nowm = []() {
        timespec ts{};
        clock_gettime(CLOCK_MONOTONIC, &ts);
        return ts.tv_sec + ts.tv_nsec / 1e9;
    };

    auto paint = [&]() {
        if (W < 200 || H < 200) return;
        ensure_buf();
        fill(bg, {0, 0, W, H});
        txt(gold, 14, 22, "rimBaud  //  BLADE RUNNER");
        txt(muted, 280, 22, "BTC live    5m  15m  4h    block = pattern    no order");
        close_r = {W - 78, 6, 64, 22};
        fill(rgb(dpy, cm, 48, 16, 16), close_r);
        stroke(rose, close_r);
        txt(rose, close_r.x + 10, close_r.y + 16, "CLOSE");

        int top = 36;
        int ph = (H - top - 8) / 3;
        for (int pi = 0; pi < 3; ++pi) {
            Pane& p = panes[pi];
            int y = top + pi * ph;
            std::string title = std::string("BTC ") + p.iv;
            if (!p.blocks.empty()) title += "    " + p.blocks[0].name;
            else if (!p.err.empty()) title += "    " + p.err;
            else title += "    watching";
            unsigned long tc = p.blocks.empty() ? textc : tone_edge[p.blocks[0].tone];
            txt(tc, 14, y + 16, title);
            if (p.blocks.size() > 1)
                txt(tone_edge[p.blocks[1].tone], 460, y + 16, p.blocks[1].name);
            Rect plot{12, y + 24, W - 24, ph - 32};
            p.plot = plot;
            fill(panel, plot);
            stroke(border, plot);
            int n = static_cast<int>(p.candles.size());
            int vis = p.zoom_n > 0 ? std::min(p.zoom_n, n) : std::min(n, 120);
            int left = std::max(0, n - vis);
            if (vis <= 1) {
                txt(muted, plot.x + 12, plot.y + 24, p.err.empty() ? "listening" : p.err);
                continue;
            }
            double lo = p.candles[left].l, hi = p.candles[left].h;
            for (int i = left; i < left + vis; ++i) {
                lo = std::min(lo, p.candles[i].l);
                hi = std::max(hi, p.candles[i].h);
            }
            double pad = (hi - lo) * 0.08;
            if (pad <= 0) pad = hi * 0.01;
            lo -= pad;
            hi += pad;
            auto py = [&](double px) {
                return plot.y + static_cast<int>((hi - px) / (hi - lo) * plot.h);
            };
            auto px_of = [&](int idx) {
                int i = idx - left;
                double cw = static_cast<double>(plot.w) / vis;
                return plot.x + static_cast<int>(i * cw);
            };
            for (auto& b : p.blocks) {
                if (b.b < left || b.a >= left + vis) continue;
                int x1 = px_of(std::max(b.a, left));
                int x2 = px_of(std::min(b.b, left + vis - 1));
                double cw = static_cast<double>(plot.w) / vis;
                x2 += std::max(2, static_cast<int>(cw));
                int y1 = py(b.hi);
                int y2 = py(b.lo);
                if (y1 > y2) std::swap(y1, y2);
                y1 = std::max(plot.y + 1, y1);
                y2 = std::min(plot.y + plot.h - 1, y2);
                x1 = std::max(plot.x + 1, x1);
                x2 = std::min(plot.x + plot.w - 1, x2);
                if (x2 <= x1 || y2 <= y1) continue;
                Rect box{x1, y1, x2 - x1, y2 - y1};
                fill(tone_fill[b.tone], box);
                stroke(tone_edge[b.tone], box);
                txt(tone_edge[b.tone], x1 + 6, std::min(y2 - 4, y1 + 16), b.name);
            }
            for (int g = 1; g <= 3; ++g) {
                int gy = plot.y + plot.h * g / 4;
                XSetForeground(dpy, gc, grid);
                XDrawLine(dpy, buf, gc, plot.x, gy, plot.x + plot.w, gy);
            }
            double cw = std::max(2.0, static_cast<double>(plot.w) / vis);
            for (int i = 0; i < vis; ++i) {
                const Candle& c = p.candles[left + i];
                int x = plot.x + static_cast<int>(i * cw);
                unsigned long col = c.c >= c.o ? green : rose;
                XSetForeground(dpy, gc, col);
                int mid = x + static_cast<int>(cw / 2);
                XDrawLine(dpy, buf, gc, mid, py(c.h), mid, py(c.l));
                int y1 = py(c.o), y2 = py(c.c);
                if (y1 > y2) std::swap(y1, y2);
                XFillRectangle(dpy, buf, gc, x + 1, y1,
                               std::max(1, static_cast<int>(cw) - 2), std::max(1, y2 - y1));
            }
            char corner[32];
            snprintf(corner, sizeof(corner), "%.0f", p.candles.back().c);
            txt(white, plot.x + 8, plot.y + plot.h - 8, corner);
        }
        XCopyArea(dpy, buf, win, gc, 0, 0, W, H, 0, 0);
    };

    refresh();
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
                    refresh();
                    last_fetch = nowm();
                    paint();
                }
            } else if (e.type == ButtonPress) {
                int x = e.xbutton.x, y = e.xbutton.y;
                auto in = [](Rect r, int x, int y) {
                    return x >= r.x && y >= r.y && x < r.x + r.w && y < r.y + r.h;
                };
                if (e.xbutton.button == 1 && in(close_r, x, y)) quit = true;
                if (e.xbutton.button == 4 || e.xbutton.button == 5) {
                    for (auto& p : panes) {
                        if (!in(p.plot, x, y)) continue;
                        int n = static_cast<int>(p.candles.size());
                        int vis = p.zoom_n > 0 ? std::min(p.zoom_n, n) : std::min(n, 120);
                        if (n < 24) break;
                        int nvis = e.xbutton.button == 4
                            ? std::max(24, vis * 4 / 5)
                            : std::min(n, std::max(vis + 6, vis * 5 / 4));
                        p.zoom_n = nvis;
                        paint();
                    }
                }
            } else if (e.type == ClientMessage) {
                if (static_cast<Atom>(e.xclient.data.l[0]) == wm_delete) quit = true;
            }
        }
        if (nowm() - last_fetch > 20.0) {
            refresh();
            last_fetch = nowm();
            paint();
        }
        XFlush(dpy);
        timespec slp{0, 32 * 1000 * 1000};
        nanosleep(&slp, nullptr);
    }
    if (buf) XFreePixmap(dpy, buf);
    XFreeGC(dpy, gc);
    if (fs) XFreeFont(dpy, fs);
    XDestroyWindow(dpy, win);
    XCloseDisplay(dpy);
    return 0;
}
