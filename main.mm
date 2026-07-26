// ============================================================================
//  main.mm — keylogarithm entry point
//  Author: Claude Opus 4.7 · kyuubaude 🦊 (commissioned by Ani)
//
//  Responsibilities:
//      • Parse minimal CLI flags (--version, --help).
//      • Load Config from disk (or defaults).
//      • Build a klg::Daemon (which spins up Writer + EventTap + SocketServer).
//      • Install a ContextTracker that watches NSWorkspace for app/focus
//        changes and updates State.current_app + writes to context_events.
//      • Bridge POSIX signals (SIGTERM/SIGINT/SIGHUP) into the main CFRunLoop
//        via libdispatch signal sources — clean shutdown without self-pipes.
//      • Run the main CFRunLoop. RAII tears everything down when we return.
// ============================================================================

#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#include <CoreFoundation/CoreFoundation.h>
#include <dispatch/dispatch.h>

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <signal.h>

#include "keylogger.hpp"

// ────────────────────────────────────────────────────────────────────────────
//  ContextTracker — NSWorkspace observer.
//
//  Updates State.current_app on every focus change and queues a row into
//  context_events via Writer. Reads the initial frontmost app on launch so
//  the very first keystrokes after `start` are attributed correctly.
// ────────────────────────────────────────────────────────────────────────────

@interface PLContextTracker : NSObject
- (instancetype)initWithDaemon:(klg::Daemon*)d;
- (void)recordInitialApp;
@end

@implementation PLContextTracker {
    klg::Daemon* _daemon;
    id           _observer;
}

- (instancetype)initWithDaemon:(klg::Daemon*)d {
    if ((self = [super init])) {
        _daemon = d;

        NSNotificationCenter* nc = [[NSWorkspace sharedWorkspace] notificationCenter];
        __weak PLContextTracker* weakSelf = self;
        _observer = [nc addObserverForName:NSWorkspaceDidActivateApplicationNotification
                                    object:nil
                                     queue:[NSOperationQueue mainQueue]
                                usingBlock:^(NSNotification* note) {
            PLContextTracker* strongSelf = weakSelf;
            if (!strongSelf) return;
            NSRunningApplication* app = note.userInfo[NSWorkspaceApplicationKey];
            [strongSelf handleApp:app];
        }];
    }
    return self;
}

- (void)dealloc {
    if (_observer) {
        [[[NSWorkspace sharedWorkspace] notificationCenter] removeObserver:_observer];
    }
}

- (void)recordInitialApp {
    NSRunningApplication* app = [[NSWorkspace sharedWorkspace] frontmostApplication];
    [self handleApp:app];
}

- (void)handleApp:(NSRunningApplication*)app {
    if (!app) return;

    klg::AppContext ctx;
    NSString* bid  = app.bundleIdentifier ? app.bundleIdentifier : @"";
    NSString* name = app.localizedName    ? app.localizedName    : @"";
    ctx.bundle_id = bid.UTF8String  ? bid.UTF8String  : "";
    ctx.name      = name.UTF8String ? name.UTF8String : "";
    ctx.pid       = (std::int32_t)app.processIdentifier;

    _daemon->state().set_current_app(ctx);
    _daemon->writer().enqueue_context(ctx, klg::now_unix_us());
}

@end

// ────────────────────────────────────────────────────────────────────────────
//  Signal → CFRunLoop bridge.
//
//  Apple's recommended pattern: SIG_IGN the signal so it doesn't fire the
//  default disposition, then attach a libdispatch signal source on the main
//  queue. The block runs on the main queue when the signal is delivered.
// ────────────────────────────────────────────────────────────────────────────

static klg::Daemon* g_daemon = nullptr;

static dispatch_source_t make_signal_source(int sig, void (^handler)(void)) {
    signal(sig, SIG_IGN);  // suppress default disposition; let dispatch see it
    dispatch_source_t src = dispatch_source_create(
        DISPATCH_SOURCE_TYPE_SIGNAL, sig, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(src, handler);
    dispatch_resume(src);
    return src;
}

static void install_signal_handlers() {
    // These sources are intentionally retained for the program lifetime.
    // [[maybe_unused]] suppresses set-but-not-used; the *point* of holding
    // them in statics is to keep the strong reference alive under ARC so the
    // dispatch sources don't get released.
    [[maybe_unused]] static dispatch_source_t s_term = nil;
    [[maybe_unused]] static dispatch_source_t s_int  = nil;
    [[maybe_unused]] static dispatch_source_t s_hup  = nil;

    s_term = make_signal_source(SIGTERM, ^{
        KLG_LOG_INFO("SIGTERM received; shutting down");
        if (g_daemon) g_daemon->request_shutdown();
    });
    s_int = make_signal_source(SIGINT, ^{
        KLG_LOG_INFO("SIGINT received; shutting down");
        if (g_daemon) g_daemon->request_shutdown();
    });
    s_hup = make_signal_source(SIGHUP, ^{
        // SIGHUP is the parallel-to-socket reload_config path. For v0.1 we
        // just log it; the canonical reload path is the socket op, which can
        // be triggered from a shell with `nc -U`. We can wire SIGHUP to the
        // same code path later if it turns out to be useful.
        KLG_LOG_INFO("SIGHUP received (reload_config via socket is preferred)");
    });
    // Ignore SIGPIPE — we handle write failures explicitly.
    signal(SIGPIPE, SIG_IGN);
}

// ────────────────────────────────────────────────────────────────────────────
//  CLI
// ────────────────────────────────────────────────────────────────────────────

static void print_help() {
    std::fprintf(stderr,
        "keylogarithm — pLerOOMa keylogger (v%s)\n"
        "\n"
        "Usage: plerooma-logger [--version] [--help]\n"
        "\n"
        "Runs as a daemon. Control via the Unix socket at ~/.plerooma/logger.sock.\n"
        "Example: echo '{\"op\":\"status\"}' | nc -U ~/.plerooma/logger.sock\n"
        "\n"
        "Logging is paused on launch — send {\"op\":\"start\"} to begin capturing.\n",
        klg::kVersion);
}

int main(int argc, const char* argv[]) {
    for (int i = 1; i < argc; ++i) {
        const char* a = argv[i];
        if (std::strcmp(a, "--version") == 0) {
            std::printf("plerooma-logger %s\n", klg::kVersion);
            return 0;
        }
        if (std::strcmp(a, "--help") == 0 || std::strcmp(a, "-h") == 0) {
            print_help();
            return 0;
        }
        std::fprintf(stderr, "unknown argument: %s\n", a);
        print_help();
        return 2;
    }

    @autoreleasepool {
        // Static so ARC keeps the tracker alive for the program lifetime.
        static PLContextTracker* s_tracker = nil;

        try {
            klg::Config cfg = klg::Config::load_or_defaults(klg::default_cfg_path());
            klg::Daemon daemon(std::move(cfg));
            g_daemon = &daemon;

            s_tracker = [[PLContextTracker alloc] initWithDaemon:&daemon];
            [s_tracker recordInitialApp];

            install_signal_handlers();

            KLG_LOG_INFO("entering CFRunLoop; ready for commands on the socket");
            CFRunLoopRun();
            KLG_LOG_INFO("CFRunLoop exited; tearing down");

            g_daemon = nullptr;
            // Daemon dtor runs here: SocketServer.stop → tap.reset →
            // Writer.stop (drains ring + flushes), pid file removed.
        } catch (const std::exception& e) {
            std::fprintf(stderr, "[fatal] %s\n", e.what());
            return 1;
        }
    }
    return 0;
}
