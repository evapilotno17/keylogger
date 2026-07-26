// ============================================================================
//  keylogarithm — pLerOOMa keylogger
//  ──────────────────────────────────────────────────────────────────────────
//  Author      : Claude Opus 4.7 · kyuubaude 🦊  (commissioned by Ani)
//  Status      : v0.1 — C++ core skeleton
//  See         : design_doc.md (same repo)
//
//  This is a header-only library. All real logic lives here; main.mm is a
//  thin entry point that instantiates a klg::Daemon, wires in the Objective-C
//  ContextTracker, and runs the main run loop.
//
//  Components (top to bottom):
//      • Event              — trivially-copyable record (ring-buffer payload)
//      • SPSCRingBuffer<T>  — single-producer single-consumer lock-free queue
//      • Config             — runtime config + JSON load/save
//      • State              — shared atomics + foreground-app snapshot
//      • Writer             — SQLite owner, batched inserts on dedicated thread
//      • EventTap           — RAII around CGEventTap; producer side
//      • SocketServer       — Unix-domain socket, NDJSON request/response API
//      • Daemon             — orchestrator: owns everything, runs main loop
//
//  Threading invariants (also documented in §3.4 of the design doc):
//      • The CGEventTap callback NEVER does I/O and NEVER takes a contended
//        lock. It pushes a record onto the ring buffer and returns. macOS
//        will disable a slow tap.
//      • SQLite is touched only from the Writer thread (except prepare/open
//        which happen on construction, before threads are spawned).
//      • The socket thread only mutates State (atomics + one short-held mutex
//        for the current-app snapshot) and reads Writer counters.
// ============================================================================

#pragma once

// ───── macOS frameworks ─────────────────────────────────────────────────────
#include <ApplicationServices/ApplicationServices.h>
#include <CoreFoundation/CoreFoundation.h>
#include <CoreGraphics/CoreGraphics.h>
#include <mach-o/dyld.h>
#include <mach/mach_time.h>

// ───── POSIX ────────────────────────────────────────────────────────────────
#include <fcntl.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <pwd.h>

// ───── SQLite ───────────────────────────────────────────────────────────────
#include <sqlite3.h>

// ───── C++ stdlib ───────────────────────────────────────────────────────────
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <filesystem>
#include <fstream>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

// ───── Third-party ──────────────────────────────────────────────────────────
#include <nlohmann/json.hpp>

namespace klg {

namespace fs = std::filesystem;
using json    = nlohmann::json;
using namespace std::chrono_literals;

// ============================================================================
//  Constants
// ============================================================================

#ifndef PLEROOMA_VERSION
#define PLEROOMA_VERSION "0.1.0-dev"
#endif

inline constexpr const char* kVersion       = PLEROOMA_VERSION;
inline constexpr int         kSchemaVersion = 1;
inline constexpr std::size_t kRingCapacity  = 1u << 14;  // 16384, power of two

// CGEventType values used as event_type in the schema. These match the raw
// macOS enum: kCGEventKeyDown=10, kCGEventKeyUp=11, kCGEventFlagsChanged=12.
inline constexpr int kEvKeyDown      = 10;
inline constexpr int kEvKeyUp        = 11;
inline constexpr int kEvFlagsChanged = 12;

// ============================================================================
//  Logging — small structured-ish logger to stderr (launchd captures stderr
//  to ~/Library/Logs/plerooma/logger.err.log). Format:
//      [iso8601] [level] message
// ============================================================================

enum class Lvl { Info, Warn, Error };

inline const char* lvl_name(Lvl l) noexcept {
    switch (l) {
        case Lvl::Info:  return "info";
        case Lvl::Warn:  return "warn";
        case Lvl::Error: return "error";
    }
    return "?";
}

inline std::string iso_now() {
    using namespace std::chrono;
    const auto now   = system_clock::now();
    const auto t     = system_clock::to_time_t(now);
    const auto us    = duration_cast<microseconds>(now.time_since_epoch()).count() % 1'000'000;
    std::tm tm{};
    ::localtime_r(&t, &tm);
    char buf[40];
    std::snprintf(buf, sizeof(buf),
                  "%04d-%02d-%02dT%02d:%02d:%02d.%06lld",
                  tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
                  tm.tm_hour, tm.tm_min, tm.tm_sec,
                  static_cast<long long>(us));
    return buf;
}

inline std::mutex& log_mu() {
    static std::mutex m;
    return m;
}

inline void log_line(Lvl l, std::string_view msg) {
    std::lock_guard lk(log_mu());
    std::fprintf(stderr, "[%s] [%s] %.*s\n",
                 iso_now().c_str(), lvl_name(l),
                 static_cast<int>(msg.size()), msg.data());
    std::fflush(stderr);
}

#define KLG_LOG_INFO(...)  ::klg::log_line(::klg::Lvl::Info,  ::klg::fmt(__VA_ARGS__))
#define KLG_LOG_WARN(...)  ::klg::log_line(::klg::Lvl::Warn,  ::klg::fmt(__VA_ARGS__))
#define KLG_LOG_ERROR(...) ::klg::log_line(::klg::Lvl::Error, ::klg::fmt(__VA_ARGS__))

// Tiny snprintf-style helper. We avoid std::format because Apple clang's
// support for it lags; this is enough for our handful of log sites.
//
// Implemented as a C-style varargs function (not a template) so we can attach
// __attribute__((format(printf, 1, 2))) — that lets clang both verify our
// format strings AND treat them as trusted, suppressing -Wformat-nonliteral.
__attribute__((format(printf, 1, 2)))
inline std::string fmt(const char* f, ...) {
    char buf[1024];
    std::va_list ap;
    va_start(ap, f);
    std::vsnprintf(buf, sizeof(buf), f, ap);
    va_end(ap);
    return buf;
}
inline std::string fmt(std::string_view s) { return std::string(s); }

// ============================================================================
//  Time helpers
// ============================================================================

inline std::int64_t now_unix_us() noexcept {
    using namespace std::chrono;
    return duration_cast<microseconds>(
        system_clock::now().time_since_epoch()
    ).count();
}

// CGEventGetTimestamp returns a CGEventTimestamp in mach_absolute_time() units.
// Convert to nanoseconds using the platform's mach timebase.
inline std::int64_t cg_event_ts_to_ns(CGEventTimestamp ts) noexcept {
    static const auto tb = []() {
        mach_timebase_info_data_t info{};
        mach_timebase_info(&info);
        return info;
    }();
    // ts * numer / denom, kept in 64-bit. For Apple Silicon numer=125, denom=3
    // (giving a ~41.67 ns granularity); on Intel both are 1.
    return static_cast<std::int64_t>(ts) * tb.numer / tb.denom;
}

// ============================================================================
//  Path helpers
//
//  Self-contained project layout: all runtime state lives at <project>/data/.
//  The binary lives at <project>/build/plerooma-logger, so we derive <project>
//  by going up two directory levels from the executable path. This works
//  whether the daemon is launched directly (./build/plerooma-logger) or via
//  launchd (which uses the same absolute path baked into the plist).
// ============================================================================

inline fs::path home_dir() {
    if (const char* h = std::getenv("HOME"); h && *h) return fs::path(h);
    if (const auto* pw = ::getpwuid(::getuid()); pw && pw->pw_dir) return fs::path(pw->pw_dir);
    return fs::path("/tmp");
}

// macOS-native way to find our own absolute path.
inline fs::path executable_path() {
    std::uint32_t size = 0;
    _NSGetExecutablePath(nullptr, &size);  // first call returns required size
    std::string buf(size, '\0');
    if (_NSGetExecutablePath(buf.data(), &size) != 0) {
        return {};
    }
    // Trim any trailing nulls that snprintf-style fill left in.
    buf.resize(std::strlen(buf.c_str()));
    std::error_code ec;
    auto canon = fs::canonical(buf, ec);
    return ec ? fs::path(buf) : canon;
}

// Binary lives at <project>/build/plerooma-logger, so go up twice.
inline fs::path project_dir() {
    static const fs::path cached = [] {
        const auto exe = executable_path();
        if (exe.empty()) return fs::current_path();   // last-resort fallback
        return exe.parent_path().parent_path();
    }();
    return cached;
}

inline fs::path default_state_dir() { return project_dir() / "data"; }
inline fs::path default_db_path()   { return default_state_dir() / "keylogger.db"; }
inline fs::path default_sock_path() { return default_state_dir() / "logger.sock"; }
inline fs::path default_pid_path()  { return default_state_dir() / "logger.pid"; }
inline fs::path default_cfg_path()  { return default_state_dir() / "config.json"; }

inline void ensure_dir(const fs::path& p) {
    std::error_code ec;
    fs::create_directories(p, ec);  // ignore "already exists"
}

// ============================================================================
//  UTF-16 → UTF-8 (only used by the Writer thread; never the tap callback)
// ============================================================================

inline std::string utf16_to_utf8(const std::uint16_t* in, std::size_t len) {
    std::string out;
    out.reserve(len * 3);
    for (std::size_t i = 0; i < len; ++i) {
        std::uint32_t cp = in[i];
        // surrogate pair?
        if (cp >= 0xD800 && cp <= 0xDBFF && i + 1 < len) {
            std::uint32_t low = in[i + 1];
            if (low >= 0xDC00 && low <= 0xDFFF) {
                cp = 0x10000u + ((cp - 0xD800u) << 10) + (low - 0xDC00u);
                ++i;
            }
        }
        if (cp < 0x80) {
            out.push_back(static_cast<char>(cp));
        } else if (cp < 0x800) {
            out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else if (cp < 0x10000) {
            out.push_back(static_cast<char>(0xE0 |  (cp >> 12)));
            out.push_back(static_cast<char>(0x80 | ((cp >>  6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 |  (cp        & 0x3F)));
        } else {
            out.push_back(static_cast<char>(0xF0 |  (cp >> 18)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | ((cp >>  6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 |  (cp        & 0x3F)));
        }
    }
    return out;
}

// ============================================================================
//  Event — trivially-copyable record. Stored by value in the ring buffer.
//  Total size ≈ 184 bytes; 16384 entries ≈ 3 MB resident in the producer-side
//  ring. UTF-16 in, UTF-8 conversion happens on the writer thread.
// ============================================================================

struct Event {
    std::int64_t  ts_unix_us;          // wall clock at capture
    std::int64_t  mach_ts_ns;          // monotonic, from CGEventGetTimestamp
    std::uint32_t event_type;          // 10/11/12
    std::uint32_t keycode;             // raw CGEvent keycode
    std::uint64_t modifier_flags;      // raw CGEventFlags bitmask
    std::int32_t  source_pid;          // PID that posted the event
    std::int32_t  process_id;          // foreground app PID at capture time
    std::uint8_t  is_repeat;
    std::uint8_t  chars_utf16_len;     // 0..4 UniChars
    std::uint16_t app_bundle_id_len;   // bytes in app_bundle_id
    std::uint16_t chars_utf16[4];      // raw UniChars; null event if len == 0
    char          app_bundle_id[128];  // not null-terminated; len above
};

static_assert(std::is_trivially_copyable_v<Event>, "Event must be POD for ring buffer");

// ============================================================================
//  SPSC ring buffer — single producer (tap callback), single consumer (writer).
//  Lock-free, fixed power-of-two capacity. No allocation on push/pop.
// ============================================================================

template <typename T, std::size_t Capacity>
class SPSCRingBuffer {
    static_assert((Capacity & (Capacity - 1)) == 0, "Capacity must be a power of two");

public:
    SPSCRingBuffer() : buf_(new T[Capacity]) {}
    ~SPSCRingBuffer() = default;

    SPSCRingBuffer(const SPSCRingBuffer&)            = delete;
    SPSCRingBuffer& operator=(const SPSCRingBuffer&) = delete;

    // Producer side. Returns false if full (caller should bump a "dropped" counter).
    bool try_push(const T& item) noexcept {
        const auto head = head_.load(std::memory_order_relaxed);
        const auto next = (head + 1) & (Capacity - 1);
        if (next == tail_.load(std::memory_order_acquire)) {
            return false;  // full
        }
        buf_[head] = item;
        head_.store(next, std::memory_order_release);
        return true;
    }

    // Consumer side.
    bool try_pop(T& out) noexcept {
        const auto tail = tail_.load(std::memory_order_relaxed);
        if (tail == head_.load(std::memory_order_acquire)) {
            return false;  // empty
        }
        out = buf_[tail];
        tail_.store((tail + 1) & (Capacity - 1), std::memory_order_release);
        return true;
    }

    // Approximate (may briefly be out of sync between the two atomics).
    std::size_t size_approx() const noexcept {
        const auto h = head_.load(std::memory_order_acquire);
        const auto t = tail_.load(std::memory_order_acquire);
        return (h - t) & (Capacity - 1);
    }

    static constexpr std::size_t capacity() noexcept { return Capacity; }

private:
    alignas(64) std::atomic<std::size_t> head_{0};
    alignas(64) std::atomic<std::size_t> tail_{0};
    std::unique_ptr<T[]>                 buf_;
};

// ============================================================================
//  Config
// ============================================================================

struct Config {
    fs::path db_path     = default_db_path();
    fs::path socket_path = default_sock_path();
    fs::path pid_path    = default_pid_path();
    fs::path config_path = default_cfg_path();

    int flush_interval_ms = 50;     // max time between flushes — in WAL+NORMAL
                                    // mode, fsync is decoupled from commit
                                    // (happens at checkpoints), so a tight
                                    // interval costs ~100μs/sec total and
                                    // makes the dashboard feel instant.
    int flush_max_events  = 1024;   // max batch size before forced flush

    json to_json() const {
        return json{
            {"db_path",           db_path.string()},
            {"socket_path",       socket_path.string()},
            {"pid_path",          pid_path.string()},
            {"flush_interval_ms", flush_interval_ms},
            {"flush_max_events",  flush_max_events},
        };
    }

    // Hash of the on-disk JSON, for the `reload_config` diagnostic response.
    static std::string hash_of(const json& j) {
        const auto s = j.dump();
        // Cheap djb2; not cryptographic.
        std::uint64_t h = 5381;
        for (char c : s) h = ((h << 5) + h) ^ static_cast<unsigned char>(c);
        return fmt("%016llx", static_cast<unsigned long long>(h));
    }

    // Load from disk, falling back to defaults for missing fields. Creates the
    // file with defaults if it doesn't exist (so the user has something to edit).
    static Config load_or_defaults(const fs::path& path) {
        Config c;
        c.config_path = path;
        ensure_dir(path.parent_path());

        if (!fs::exists(path)) {
            std::ofstream f(path);
            f << c.to_json().dump(2) << "\n";
            return c;
        }

        std::ifstream f(path);
        if (!f) {
            KLG_LOG_WARN("config file present but unreadable; using defaults");
            return c;
        }
        json j;
        try {
            f >> j;
        } catch (const std::exception& e) {
            KLG_LOG_WARN("config parse failed (%s); using defaults", e.what());
            return c;
        }
        if (j.contains("db_path"))           c.db_path           = j["db_path"].get<std::string>();
        if (j.contains("socket_path"))       c.socket_path       = j["socket_path"].get<std::string>();
        if (j.contains("pid_path"))          c.pid_path          = j["pid_path"].get<std::string>();
        if (j.contains("flush_interval_ms")) c.flush_interval_ms = j["flush_interval_ms"].get<int>();
        if (j.contains("flush_max_events"))  c.flush_max_events  = j["flush_max_events"].get<int>();
        return c;
    }
};

// ============================================================================
//  AppContext + State
//
//  State is a thin shared-data layer. Counters are atomic. The current-app
//  snapshot is guarded by a tiny mutex because it's a struct of strings —
//  but reads happen on every keystroke, so we keep the lock-held region to a
//  memcpy and the mutex is uncontested 99.99% of the time (writer = focus
//  changes, which fire tens-of-times-per-minute at worst).
// ============================================================================

struct AppContext {
    std::string  bundle_id;
    std::string  name;
    std::int32_t pid = 0;
};

class State {
public:
    // logging gate
    std::atomic<bool> logging_enabled{false};
    std::atomic<bool> shutdown_requested{false};

    // counters / diagnostics
    std::atomic<std::int64_t> events_written_total{0};
    std::atomic<std::int64_t> events_written_since_start{0};
    std::atomic<std::int64_t> events_dropped_total{0};
    std::atomic<std::int64_t> events_seen_while_paused{0};
    std::atomic<std::int64_t> last_flush_ts_us{0};
    std::atomic<std::int64_t> last_event_ts_us{0};
    std::atomic<std::int64_t> started_at_us{0};
    std::atomic<bool>          tap_alive{false};

    // foreground app snapshot — touched by both the tap callback (read) and
    // the ContextTracker (write). Short-held mutex; no waiting on I/O.
    void set_current_app(const AppContext& ctx) {
        std::lock_guard lk(ctx_mu_);
        current_ = ctx;
    }

    AppContext get_current_app() const {
        std::lock_guard lk(ctx_mu_);
        return current_;
    }

    // Fast path for the tap callback: copy bundle_id into a fixed buffer +
    // return the foreground pid. Avoids constructing a std::string on the
    // hot path.
    void snapshot_into_event(Event& e) const {
        std::lock_guard lk(ctx_mu_);
        const auto& s = current_.bundle_id;
        const std::size_t n = std::min(s.size(), sizeof(e.app_bundle_id));
        std::memcpy(e.app_bundle_id, s.data(), n);
        e.app_bundle_id_len = static_cast<std::uint16_t>(n);
        e.process_id        = current_.pid;
    }

private:
    mutable std::mutex ctx_mu_;
    AppContext         current_;
};

// ============================================================================
//  SQLite RAII helpers
// ============================================================================

struct SqliteCloser  { void operator()(sqlite3* db)        const noexcept { if (db) sqlite3_close_v2(db); } };
struct StmtFinalizer { void operator()(sqlite3_stmt* stmt) const noexcept { if (stmt) sqlite3_finalize(stmt); } };
using SqliteHandle = std::unique_ptr<sqlite3,      SqliteCloser>;
using StmtHandle   = std::unique_ptr<sqlite3_stmt, StmtFinalizer>;

inline void sqlite_exec_or_throw(sqlite3* db, const char* sql) {
    char* err = nullptr;
    if (sqlite3_exec(db, sql, nullptr, nullptr, &err) != SQLITE_OK) {
        std::string msg = err ? err : "?";
        sqlite3_free(err);
        throw std::runtime_error("sqlite exec failed: " + std::string(sql) + " — " + msg);
    }
}

// ============================================================================
//  Writer — owns SQLite + a dedicated thread. Pulls from the ring buffer in
//  batched transactions; also serializes context_events inserts via a small
//  pending queue.
// ============================================================================

class Writer {
public:
    using Ring = SPSCRingBuffer<Event, kRingCapacity>;

    Writer(Config cfg, State& state, Ring& ring)
        : cfg_(std::move(cfg)), state_(state), ring_(ring) {
        ensure_dir(cfg_.db_path.parent_path());
        open_db();
        configure_pragmas();
        bootstrap_schema();
        prepare_stmts();
    }

    ~Writer() { stop(); }

    Writer(const Writer&)            = delete;
    Writer& operator=(const Writer&) = delete;

    void start() {
        running_.store(true, std::memory_order_release);
        thr_ = std::thread([this] { run(); });
    }

    void stop() {
        bool was = running_.exchange(false, std::memory_order_acq_rel);
        if (was) {
            cv_.notify_all();
            if (thr_.joinable()) thr_.join();
        }
        // Drain anything still in the ring + pending contexts after the
        // thread has joined. Safe because we're now single-threaded again.
        drain_remaining();
        finalize_stmts();
    }

    // Called from the ContextTracker (main thread). Queued + flushed by the
    // writer thread to keep all sqlite traffic on one thread.
    void enqueue_context(AppContext ctx, std::int64_t ts_unix_us, std::string window_title = {}) {
        PendingContext p{ts_unix_us, std::move(ctx), std::move(window_title)};
        {
            std::lock_guard lk(ctx_q_mu_);
            ctx_q_.push_back(std::move(p));
        }
        cv_.notify_one();
    }

    std::int64_t db_size_bytes() const {
        std::error_code ec;
        const auto sz = fs::file_size(cfg_.db_path, ec);
        return ec ? 0 : static_cast<std::int64_t>(sz);
    }

    const fs::path& db_path() const noexcept { return cfg_.db_path; }

private:
    struct PendingContext {
        std::int64_t ts_unix_us;
        AppContext   ctx;
        std::string  window_title;
    };

    void open_db() {
        sqlite3* raw = nullptr;
        const int rc = sqlite3_open_v2(
            cfg_.db_path.c_str(),
            &raw,
            SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | SQLITE_OPEN_FULLMUTEX,
            nullptr
        );
        if (rc != SQLITE_OK) {
            std::string err = raw ? sqlite3_errmsg(raw) : "(null db)";
            if (raw) sqlite3_close_v2(raw);
            throw std::runtime_error("sqlite_open_v2 failed: " + err);
        }
        db_.reset(raw);
    }

    void configure_pragmas() {
        sqlite_exec_or_throw(db_.get(), "PRAGMA journal_mode = WAL;");
        sqlite_exec_or_throw(db_.get(), "PRAGMA synchronous = NORMAL;");
        sqlite_exec_or_throw(db_.get(), "PRAGMA temp_store = MEMORY;");
        sqlite_exec_or_throw(db_.get(), "PRAGMA foreign_keys = ON;");
    }

    void bootstrap_schema() {
        sqlite_exec_or_throw(db_.get(), R"sql(
            CREATE TABLE IF NOT EXISTS events (
                id              INTEGER PRIMARY KEY,
                ts_unix_us      INTEGER NOT NULL,
                mach_ts_ns      INTEGER NOT NULL,
                event_type      INTEGER NOT NULL,
                keycode         INTEGER NOT NULL,
                characters      TEXT,
                modifier_flags  INTEGER NOT NULL,
                is_repeat       INTEGER NOT NULL,
                app_bundle_id   TEXT    NOT NULL,
                source_pid      INTEGER NOT NULL,
                process_id      INTEGER NOT NULL
            );
        )sql");
        sqlite_exec_or_throw(db_.get(),
            "CREATE INDEX IF NOT EXISTS events_ts ON events(ts_unix_us);");
        sqlite_exec_or_throw(db_.get(),
            "CREATE INDEX IF NOT EXISTS events_app_ts ON events(app_bundle_id, ts_unix_us);");

        sqlite_exec_or_throw(db_.get(), R"sql(
            CREATE TABLE IF NOT EXISTS context_events (
                id              INTEGER PRIMARY KEY,
                ts_unix_us      INTEGER NOT NULL,
                app_bundle_id   TEXT    NOT NULL,
                app_name        TEXT,
                window_title    TEXT,
                url             TEXT
            );
        )sql");
        sqlite_exec_or_throw(db_.get(),
            "CREATE INDEX IF NOT EXISTS context_ts ON context_events(ts_unix_us);");

        sqlite_exec_or_throw(db_.get(), R"sql(
            CREATE TABLE IF NOT EXISTS meta (
                key    TEXT PRIMARY KEY,
                value  TEXT NOT NULL
            );
        )sql");

        upsert_meta("schema_version",  std::to_string(kSchemaVersion));
        upsert_meta("logger_version",  kVersion);
        upsert_meta("last_startup_us", std::to_string(now_unix_us()));
    }

    void upsert_meta(std::string_view key, std::string_view value) {
        const char* sql = "INSERT INTO meta(key,value) VALUES(?1,?2) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value;";
        sqlite3_stmt* s = nullptr;
        if (sqlite3_prepare_v2(db_.get(), sql, -1, &s, nullptr) != SQLITE_OK) {
            KLG_LOG_WARN("upsert_meta prepare failed: %s", sqlite3_errmsg(db_.get()));
            return;
        }
        StmtHandle guard(s);
        sqlite3_bind_text(s, 1, key.data(),   static_cast<int>(key.size()),   SQLITE_TRANSIENT);
        sqlite3_bind_text(s, 2, value.data(), static_cast<int>(value.size()), SQLITE_TRANSIENT);
        if (sqlite3_step(s) != SQLITE_DONE) {
            KLG_LOG_WARN("upsert_meta step failed: %s", sqlite3_errmsg(db_.get()));
        }
    }

    void prepare_stmts() {
        const char* ev_sql =
            "INSERT INTO events("
            "  ts_unix_us, mach_ts_ns, event_type, keycode, characters,"
            "  modifier_flags, is_repeat, app_bundle_id, source_pid, process_id"
            ") VALUES (?,?,?,?,?,?,?,?,?,?);";
        sqlite3_stmt* s = nullptr;
        if (sqlite3_prepare_v2(db_.get(), ev_sql, -1, &s, nullptr) != SQLITE_OK) {
            throw std::runtime_error(std::string("prepare events failed: ") + sqlite3_errmsg(db_.get()));
        }
        insert_event_.reset(s);

        const char* ctx_sql =
            "INSERT INTO context_events(ts_unix_us, app_bundle_id, app_name, window_title, url) "
            "VALUES (?,?,?,?,?);";
        s = nullptr;
        if (sqlite3_prepare_v2(db_.get(), ctx_sql, -1, &s, nullptr) != SQLITE_OK) {
            throw std::runtime_error(std::string("prepare context_events failed: ") + sqlite3_errmsg(db_.get()));
        }
        insert_ctx_.reset(s);
    }

    void finalize_stmts() {
        insert_event_.reset();
        insert_ctx_.reset();
    }

    void run() {
        KLG_LOG_INFO("writer thread started");
        const auto interval = std::chrono::milliseconds(cfg_.flush_interval_ms);

        std::vector<Event> batch;
        batch.reserve(static_cast<std::size_t>(cfg_.flush_max_events));

        while (running_.load(std::memory_order_acquire)) {
            // Drain up to flush_max_events from the ring.
            batch.clear();
            Event e{};
            while (batch.size() < static_cast<std::size_t>(cfg_.flush_max_events)
                   && ring_.try_pop(e)) {
                batch.push_back(e);
            }

            // Drain queued context events (cheap, low frequency).
            std::deque<PendingContext> ctx_local;
            {
                std::lock_guard lk(ctx_q_mu_);
                ctx_local.swap(ctx_q_);
            }

            if (!batch.empty() || !ctx_local.empty()) {
                commit_batch(batch, ctx_local);
            }

            // Sleep until either: a new wakeup (cv notify on stop / context),
            // or the flush interval elapses. Polling cadence is bounded.
            std::unique_lock lk(cv_mu_);
            cv_.wait_for(lk, interval, [this] {
                return !running_.load(std::memory_order_acquire);
            });
        }
        KLG_LOG_INFO("writer thread exiting");
    }

    void drain_remaining() {
        std::vector<Event> batch;
        batch.reserve(1024);
        Event e{};
        while (ring_.try_pop(e)) batch.push_back(e);

        std::deque<PendingContext> ctx_local;
        {
            std::lock_guard lk(ctx_q_mu_);
            ctx_local.swap(ctx_q_);
        }
        if (!batch.empty() || !ctx_local.empty()) commit_batch(batch, ctx_local);
    }

    void commit_batch(const std::vector<Event>& events, const std::deque<PendingContext>& ctxs) {
        char* err = nullptr;
        if (sqlite3_exec(db_.get(), "BEGIN IMMEDIATE;", nullptr, nullptr, &err) != SQLITE_OK) {
            KLG_LOG_WARN("BEGIN failed: %s", err ? err : "?");
            sqlite3_free(err);
            return;
        }

        std::int64_t written = 0;
        for (const auto& e : events) {
            if (insert_one(e)) ++written;
        }
        for (const auto& c : ctxs) {
            insert_context_row(c);
        }

        if (sqlite3_exec(db_.get(), "COMMIT;", nullptr, nullptr, &err) != SQLITE_OK) {
            KLG_LOG_WARN("COMMIT failed: %s — rolling back", err ? err : "?");
            sqlite3_free(err); err = nullptr;
            sqlite3_exec(db_.get(), "ROLLBACK;", nullptr, nullptr, nullptr);
            return;
        }

        state_.events_written_total.fetch_add(written, std::memory_order_relaxed);
        state_.events_written_since_start.fetch_add(written, std::memory_order_relaxed);
        state_.last_flush_ts_us.store(now_unix_us(), std::memory_order_relaxed);
    }

    bool insert_one(const Event& e) {
        sqlite3_stmt* s = insert_event_.get();
        sqlite3_reset(s);
        sqlite3_clear_bindings(s);

        int col = 1;
        sqlite3_bind_int64(s, col++, e.ts_unix_us);
        sqlite3_bind_int64(s, col++, e.mach_ts_ns);
        sqlite3_bind_int  (s, col++, static_cast<int>(e.event_type));
        sqlite3_bind_int  (s, col++, static_cast<int>(e.keycode));

        if (e.chars_utf16_len > 0) {
            // Convert UTF-16 → UTF-8 lazily, only on the writer thread.
            const auto utf8 = utf16_to_utf8(e.chars_utf16, e.chars_utf16_len);
            sqlite3_bind_text(s, col++, utf8.data(), static_cast<int>(utf8.size()), SQLITE_TRANSIENT);
        } else {
            sqlite3_bind_null(s, col++);
        }

        sqlite3_bind_int64(s, col++, static_cast<sqlite3_int64>(e.modifier_flags));
        sqlite3_bind_int  (s, col++, static_cast<int>(e.is_repeat));
        sqlite3_bind_text (s, col++, e.app_bundle_id, e.app_bundle_id_len, SQLITE_TRANSIENT);
        sqlite3_bind_int  (s, col++, e.source_pid);
        sqlite3_bind_int  (s, col++, e.process_id);

        if (sqlite3_step(s) != SQLITE_DONE) {
            KLG_LOG_WARN("insert event step failed: %s", sqlite3_errmsg(db_.get()));
            return false;
        }
        return true;
    }

    void insert_context_row(const PendingContext& c) {
        sqlite3_stmt* s = insert_ctx_.get();
        sqlite3_reset(s);
        sqlite3_clear_bindings(s);
        int col = 1;
        sqlite3_bind_int64(s, col++, c.ts_unix_us);
        sqlite3_bind_text (s, col++, c.ctx.bundle_id.data(), static_cast<int>(c.ctx.bundle_id.size()), SQLITE_TRANSIENT);
        if (!c.ctx.name.empty())
            sqlite3_bind_text(s, col++, c.ctx.name.data(), static_cast<int>(c.ctx.name.size()), SQLITE_TRANSIENT);
        else
            sqlite3_bind_null(s, col++);
        if (!c.window_title.empty())
            sqlite3_bind_text(s, col++, c.window_title.data(), static_cast<int>(c.window_title.size()), SQLITE_TRANSIENT);
        else
            sqlite3_bind_null(s, col++);
        sqlite3_bind_null(s, col++);  // url — wired up later if needed

        if (sqlite3_step(s) != SQLITE_DONE) {
            KLG_LOG_WARN("insert context step failed: %s", sqlite3_errmsg(db_.get()));
        }
    }

    Config       cfg_;
    State&       state_;
    Ring&        ring_;
    SqliteHandle db_;
    StmtHandle   insert_event_;
    StmtHandle   insert_ctx_;

    std::atomic<bool>        running_{false};
    std::thread              thr_;
    std::mutex               cv_mu_;
    std::condition_variable  cv_;

    std::mutex               ctx_q_mu_;
    std::deque<PendingContext> ctx_q_;
};

// ============================================================================
//  EventTap — RAII around CGEventTap. The producer side of the ring buffer.
//  Owned and driven by Daemon; runs on the main thread's CFRunLoop.
// ============================================================================

class EventTap {
public:
    using Ring = SPSCRingBuffer<Event, kRingCapacity>;

    EventTap(State& state, Ring& ring)
        : state_(state), ring_(ring) {
        install();
    }

    ~EventTap() { uninstall(); }

    EventTap(const EventTap&)            = delete;
    EventTap& operator=(const EventTap&) = delete;

    bool alive() const noexcept { return tap_ != nullptr; }

    // Re-enable the tap if macOS disabled it (which it does if the callback
    // is too slow or if certain timeouts elapse). Cheap, idempotent.
    void ensure_enabled() {
        if (tap_ && !CGEventTapIsEnabled(tap_)) {
            CGEventTapEnable(tap_, true);
            KLG_LOG_WARN("tap was disabled by the OS; re-enabled");
        }
    }

private:
    void install() {
        const CGEventMask mask =
            CGEventMaskBit(kCGEventKeyDown) |
            CGEventMaskBit(kCGEventKeyUp)   |
            CGEventMaskBit(kCGEventFlagsChanged);

        tap_ = CGEventTapCreate(
            kCGSessionEventTap,        // session-level: covers the whole user session
            kCGHeadInsertEventTap,
            kCGEventTapOptionListenOnly,
            mask,
            &EventTap::callback_thunk,
            this
        );
        if (!tap_) {
            state_.tap_alive.store(false, std::memory_order_release);
            KLG_LOG_ERROR("CGEventTapCreate returned NULL — Accessibility / Input Monitoring permission missing?");
            return;
        }
        src_ = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, tap_, 0);
        CFRunLoopAddSource(CFRunLoopGetCurrent(), src_, kCFRunLoopCommonModes);
        CGEventTapEnable(tap_, true);
        state_.tap_alive.store(true, std::memory_order_release);
        KLG_LOG_INFO("event tap installed");
    }

    void uninstall() {
        if (src_) {
            CFRunLoopRemoveSource(CFRunLoopGetCurrent(), src_, kCFRunLoopCommonModes);
            CFRelease(src_);
            src_ = nullptr;
        }
        if (tap_) {
            CGEventTapEnable(tap_, false);
            CFRelease(tap_);
            tap_ = nullptr;
        }
        state_.tap_alive.store(false, std::memory_order_release);
    }

    static CGEventRef callback_thunk(CGEventTapProxy /*proxy*/,
                                     CGEventType     type,
                                     CGEventRef      event,
                                     void*           refcon) {
        return static_cast<EventTap*>(refcon)->handle(type, event);
    }

    CGEventRef handle(CGEventType type, CGEventRef event) noexcept {
        // The system may notify us that the tap was disabled (timeout / user
        // input). Re-enable and return the event unchanged.
        if (type == kCGEventTapDisabledByTimeout ||
            type == kCGEventTapDisabledByUserInput) {
            if (tap_) CGEventTapEnable(tap_, true);
            return event;
        }

        // Only handle the three keyboard event types we asked for. (Tap is
        // ListenOnly, so we never modify the event regardless.)
        if (type != kCGEventKeyDown && type != kCGEventKeyUp && type != kCGEventFlagsChanged) {
            return event;
        }

        const std::int64_t ts_us = now_unix_us();
        state_.last_event_ts_us.store(ts_us, std::memory_order_relaxed);

        // If logging is paused, count and drop. Keeping the tap installed
        // means we don't re-trigger permission prompts on toggle.
        if (!state_.logging_enabled.load(std::memory_order_acquire)) {
            state_.events_seen_while_paused.fetch_add(1, std::memory_order_relaxed);
            return event;
        }

        Event e{};
        e.ts_unix_us     = ts_us;
        e.mach_ts_ns     = cg_event_ts_to_ns(CGEventGetTimestamp(event));
        e.event_type     = static_cast<std::uint32_t>(type);
        e.keycode        = static_cast<std::uint32_t>(
            CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode));
        e.modifier_flags = static_cast<std::uint64_t>(CGEventGetFlags(event));
        e.is_repeat      = static_cast<std::uint8_t>(
            CGEventGetIntegerValueField(event, kCGKeyboardEventAutorepeat));
        e.source_pid     = static_cast<std::int32_t>(
            CGEventGetIntegerValueField(event, kCGEventSourceUnixProcessID));

        // Unicode characters — only meaningful for KeyDown / KeyUp; flags-changed
        // events have no character payload.
        if (type != kCGEventFlagsChanged) {
            UniChar  buf[4]{};
            UniCharCount produced = 0;
            CGEventKeyboardGetUnicodeString(event, 4, &produced, buf);
            const auto n = std::min<UniCharCount>(produced, 4);
            for (UniCharCount i = 0; i < n; ++i) e.chars_utf16[i] = buf[i];
            e.chars_utf16_len = static_cast<std::uint8_t>(n);
        }

        // Foreground-app snapshot — short mutex hold (just a memcpy + int read).
        state_.snapshot_into_event(e);

        if (!ring_.try_push(e)) {
            state_.events_dropped_total.fetch_add(1, std::memory_order_relaxed);
        }
        return event;
    }

    State&            state_;
    Ring&             ring_;
    CFMachPortRef     tap_ = nullptr;
    CFRunLoopSourceRef src_ = nullptr;
};

// ============================================================================
//  SocketServer — Unix-domain socket, NDJSON request/response.
//
//  Runs on its own thread with a blocking accept() loop. One connection at a
//  time; commands are fast (sub-ms). Permissions on the socket file are 0600
//  so only the owning user can connect.
// ============================================================================

class SocketServer {
public:
    SocketServer(Config& cfg, State& state, Writer& writer)
        : cfg_(cfg), state_(state), writer_(writer) {}

    ~SocketServer() { stop(); }

    SocketServer(const SocketServer&)            = delete;
    SocketServer& operator=(const SocketServer&) = delete;

    void start() {
        bind_and_listen();
        running_.store(true, std::memory_order_release);
        thr_ = std::thread([this] { run(); });
    }

    void stop() {
        if (!running_.exchange(false, std::memory_order_acq_rel)) return;
        // Unblock accept() by shutting down + closing.
        if (listen_fd_ >= 0) {
            ::shutdown(listen_fd_, SHUT_RDWR);
            ::close(listen_fd_);
            listen_fd_ = -1;
        }
        if (thr_.joinable()) thr_.join();
        std::error_code ec;
        fs::remove(cfg_.socket_path, ec);
    }

private:
    void bind_and_listen() {
        ensure_dir(cfg_.socket_path.parent_path());
        // Stale socket from a previous unclean exit?
        std::error_code ec;
        fs::remove(cfg_.socket_path, ec);

        listen_fd_ = ::socket(AF_UNIX, SOCK_STREAM, 0);
        if (listen_fd_ < 0) throw std::runtime_error("socket(AF_UNIX) failed");

        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        const auto path_str = cfg_.socket_path.string();
        if (path_str.size() >= sizeof(addr.sun_path))
            throw std::runtime_error("socket path too long: " + path_str);
        std::strncpy(addr.sun_path, path_str.c_str(), sizeof(addr.sun_path) - 1);

        if (::bind(listen_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0) {
            throw std::runtime_error("bind failed: " + std::string(std::strerror(errno)));
        }
        ::chmod(path_str.c_str(), 0600);

        if (::listen(listen_fd_, 4) < 0) {
            throw std::runtime_error("listen failed: " + std::string(std::strerror(errno)));
        }
        KLG_LOG_INFO("socket server listening on %s", path_str.c_str());
    }

    void run() {
        while (running_.load(std::memory_order_acquire)) {
            sockaddr_un peer{};
            socklen_t len = sizeof(peer);
            int cfd = ::accept(listen_fd_, reinterpret_cast<sockaddr*>(&peer), &len);
            if (cfd < 0) {
                if (!running_.load(std::memory_order_acquire)) break;
                if (errno == EINTR) continue;
                KLG_LOG_WARN("accept failed: %s", std::strerror(errno));
                continue;
            }
            handle_client(cfd);
            ::close(cfd);
        }
    }

    void handle_client(int fd) {
        std::string buf;
        buf.reserve(256);
        char chunk[256];
        // Read one NDJSON line. Bounded to ~16 KiB request.
        constexpr std::size_t max_req = 16 * 1024;
        while (buf.size() < max_req) {
            const ssize_t n = ::read(fd, chunk, sizeof(chunk));
            if (n <= 0) return;
            buf.append(chunk, static_cast<std::size_t>(n));
            if (buf.find('\n') != std::string::npos) break;
        }
        const auto nl = buf.find('\n');
        const std::string line = (nl == std::string::npos) ? buf : buf.substr(0, nl);

        json req;
        try { req = json::parse(line); }
        catch (const std::exception& e) {
            write_response(fd, json{{"ok", false}, {"error", std::string("parse: ") + e.what()}});
            return;
        }
        if (!req.contains("op") || !req["op"].is_string()) {
            write_response(fd, json{{"ok", false}, {"error", "missing op"}});
            return;
        }
        const std::string op = req["op"];
        try {
            write_response(fd, dispatch(op, req));
        } catch (const std::exception& e) {
            write_response(fd, json{{"ok", false}, {"error", e.what()}});
        }
    }

    static void write_response(int fd, const json& j) {
        const std::string s = j.dump() + "\n";
        const char* p = s.data();
        std::size_t left = s.size();
        while (left > 0) {
            ssize_t n = ::write(fd, p, left);
            if (n < 0) { if (errno == EINTR) continue; return; }
            p += n; left -= static_cast<std::size_t>(n);
        }
    }

    json dispatch(const std::string& op, const json& /*req*/) {
        if (op == "start")         return op_start();
        if (op == "pause")         return op_pause();
        if (op == "status")        return op_status();
        if (op == "reload_config") return op_reload();
        if (op == "health")        return op_health();
        if (op == "version")       return json{{"ok", true}, {"version", kVersion}};
        return json{{"ok", false}, {"error", "unknown op: " + op}};
    }

    json op_start() {
        const bool was = state_.logging_enabled.exchange(true, std::memory_order_acq_rel);
        return json{{"ok", true}, {"was_running", was}, {"started_at", now_unix_us()}};
    }

    json op_pause() {
        const bool was = state_.logging_enabled.exchange(false, std::memory_order_acq_rel);
        return json{{"ok", true}, {"was_running", was}, {"paused_at", now_unix_us()}};
    }

    json op_status() {
        const auto app = state_.get_current_app();
        return json{
            {"ok", true},
            {"running",                    state_.logging_enabled.load()},
            {"db_path",                    writer_.db_path().string()},
            {"db_size_bytes",              writer_.db_size_bytes()},
            {"started_at_us",              state_.started_at_us.load()},
            {"uptime_seconds",             (now_unix_us() - state_.started_at_us.load()) / 1'000'000},
            {"events_written_total",       state_.events_written_total.load()},
            {"events_written_since_start", state_.events_written_since_start.load()},
            {"events_dropped_total",       state_.events_dropped_total.load()},
            {"events_seen_while_paused",   state_.events_seen_while_paused.load()},
            {"last_flush_ts_us",           state_.last_flush_ts_us.load()},
            {"last_event_ts_us",           state_.last_event_ts_us.load()},
            {"current_app_bundle_id",      app.bundle_id},
            {"current_app_name",           app.name},
        };
    }

    json op_reload() {
        // Atomic from the caller's perspective: pause → reload → restore.
        const bool was_running = state_.logging_enabled.exchange(false, std::memory_order_acq_rel);
        json prev = cfg_.to_json();
        try {
            cfg_ = Config::load_or_defaults(cfg_.config_path);
        } catch (const std::exception& e) {
            if (was_running) state_.logging_enabled.store(true, std::memory_order_release);
            return json{{"ok", false}, {"error", std::string("reload failed: ") + e.what()}};
        }
        if (was_running) state_.logging_enabled.store(true, std::memory_order_release);
        return json{
            {"ok", true},
            {"prev_config_hash", Config::hash_of(prev)},
            {"new_config_hash",  Config::hash_of(cfg_.to_json())},
        };
    }

    json op_health() {
        std::error_code ec;
        const auto space = fs::space(writer_.db_path().parent_path(), ec);
        const std::int64_t free_b = ec ? -1 : static_cast<std::int64_t>(space.available);

        const std::int64_t last_ev = state_.last_event_ts_us.load();
        const std::int64_t age_us  = last_ev > 0 ? (now_unix_us() - last_ev) : -1;

        return json{
            {"ok", true},
            {"tap_alive",                  state_.tap_alive.load()},
            // We can't reliably introspect TCC permissions without UI; the
            // effective signal is "are events arriving?", which is below.
            {"permission_accessibility",   nullptr},
            {"permission_input_monitoring", nullptr},
            {"db_writable",                fs::exists(writer_.db_path())},
            {"disk_free_bytes",            free_b},
            {"seconds_since_last_event",   age_us < 0 ? -1 : (age_us / 1'000'000)},
        };
    }

    Config&  cfg_;
    State&   state_;
    Writer&  writer_;
    int      listen_fd_ = -1;
    std::atomic<bool> running_{false};
    std::thread       thr_;
};

// ============================================================================
//  Daemon — orchestrator. Builds the components in the right order, runs the
//  main CFRunLoop, and tears everything down via RAII in reverse construction
//  order.
// ============================================================================

class Daemon {
public:
    using ContextSink = std::function<void(AppContext, std::int64_t, std::string)>;

    explicit Daemon(Config cfg) : cfg_(std::move(cfg)) {
        state_.started_at_us.store(now_unix_us(), std::memory_order_release);

        writer_ = std::make_unique<Writer>(cfg_, state_, ring_);
        writer_->start();

        tap_ = std::make_unique<EventTap>(state_, ring_);

        socket_ = std::make_unique<SocketServer>(cfg_, state_, *writer_);
        socket_->start();

        write_pid_file();
        KLG_LOG_INFO("daemon started (pid=%lld, version=%s); logging is PAUSED",
                     static_cast<long long>(::getpid()), kVersion);
    }

    ~Daemon() {
        // Destruction order matters: stop accepting socket commands first,
        // then tear down the tap (producer), then the writer (consumer), so
        // the ring is fully drained.
        if (socket_) socket_->stop();
        tap_.reset();
        if (writer_) writer_->stop();
        remove_pid_file();
        KLG_LOG_INFO("daemon stopped");
    }

    State&        state()  noexcept { return state_; }
    Writer&       writer() noexcept { return *writer_; }
    EventTap*     tap()    noexcept { return tap_.get(); }
    const Config& config() const noexcept { return cfg_; }

    // Used by the signal-handler dispatch source in main.mm.
    void request_shutdown() {
        state_.shutdown_requested.store(true, std::memory_order_release);
        CFRunLoopStop(CFRunLoopGetMain());
    }

private:
    void write_pid_file() {
        ensure_dir(cfg_.pid_path.parent_path());
        std::ofstream f(cfg_.pid_path, std::ios::trunc);
        if (f) f << ::getpid() << "\n";
    }
    void remove_pid_file() {
        std::error_code ec;
        fs::remove(cfg_.pid_path, ec);
    }

    Config                          cfg_;
    State                           state_;
    SPSCRingBuffer<Event, kRingCapacity> ring_;
    std::unique_ptr<Writer>         writer_;
    std::unique_ptr<EventTap>       tap_;
    std::unique_ptr<SocketServer>   socket_;
};

}  // namespace klg
