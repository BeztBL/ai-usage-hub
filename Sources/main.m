#import <Cocoa/Cocoa.h>
#import <WebKit/WebKit.h>

static const CGFloat dashboardWidth = 428.0;
static const CGFloat initialDashboardHeight = 480.0;
static const CGFloat compactStatusWidth = 20.0;

// Keeps the value about four digits wide so the status item does not jump around.
static NSString *AUHFormatUSD(double v) {
    if (v >= 1000.0) return [NSString stringWithFormat:@"%.1fk", v / 1000.0];
    if (v >= 100.0) return [NSString stringWithFormat:@"%.0f", v];
    if (v >= 10.0) return [NSString stringWithFormat:@"%.1f", v];
    return [NSString stringWithFormat:@"%.2f", v];
}

// Value in medium-weight tabular digits; "$", labels and separators small and secondary.
static NSAttributedString *AUHMenuBarTitle(NSArray<NSDictionary *> *parts) {
    NSFont *valueFont = [NSFont monospacedDigitSystemFontOfSize:12.0 weight:NSFontWeightMedium];
    NSFont *minorFont = [NSFont systemFontOfSize:10.0 weight:NSFontWeightRegular];
    NSDictionary *valueAttrs = @{NSFontAttributeName: valueFont,
                                 NSForegroundColorAttributeName: NSColor.labelColor};
    NSDictionary *minorAttrs = @{NSFontAttributeName: minorFont,
                                 NSForegroundColorAttributeName: NSColor.secondaryLabelColor,
                                 NSBaselineOffsetAttributeName: @0.5};
    NSMutableAttributedString *title = [[NSMutableAttributedString alloc] init];
    void (^add)(NSString *, NSDictionary *) = ^(NSString *text, NSDictionary *attrs) {
        [title appendAttributedString:[[NSAttributedString alloc] initWithString:text attributes:attrs]];
    };
    [parts enumerateObjectsUsingBlock:^(NSDictionary *part, NSUInteger idx, BOOL *stop) {
        if (idx > 0) add(@"  ·  ", minorAttrs);
        NSString *label = part[@"label"];
        if (label.length > 0) add([label stringByAppendingString:@" "], minorAttrs);
        add(@"$", minorAttrs);
        add(part[@"value"], valueAttrs);
    }];
    return title;
}

@interface AppDelegate : NSObject <NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate>
@property (strong, nonatomic) NSStatusItem *statusItem;
@property (strong, nonatomic) NSPopover *popover;
@property (strong, nonatomic) NSWindow *fallbackWindow;
@property (strong, nonatomic) WKWebView *webView;
@property (strong, nonatomic) NSTimer *timer;
@property (copy, nonatomic) NSString *resDir;
@property (copy, nonatomic) NSString *dataDir;
@property (copy, nonatomic) NSString *barStyle;
@property (copy, nonatomic) NSString *barScope;
@property (copy, nonatomic) NSString *uiLang;
@property (assign, nonatomic) BOOL showInDock;
@property (assign, nonatomic) BOOL statusOccluded;
@property (assign, nonatomic) BOOL compactStatusItem;
@property (assign, nonatomic) CGFloat dashboardHeight;
@property (copy, nonatomic) NSDictionary *latestPayload;
@property (assign, nonatomic) BOOL pageLoaded;
@property (assign, nonatomic) BOOL xaiImportInProgress;
@property (assign, nonatomic) BOOL engineInFlight;
@property (assign, nonatomic) BOOL pendingForceSync;
@end

@implementation AppDelegate

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    NSString *bundleRes = [[NSBundle mainBundle] resourcePath];
    self.resDir = bundleRes ?: [[NSFileManager defaultManager] currentDirectoryPath];
    self.dataDir = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support/AIUsageHub"];
    [[NSFileManager defaultManager] createDirectoryAtPath:self.dataDir
                              withIntermediateDirectories:YES
                                               attributes:@{NSFilePosixPermissions: @(0700)}
                                                    error:nil];

    NSString *pricingPath = [self.dataDir stringByAppendingPathComponent:@"pricing.json"];
    NSString *defaultPricing = [self.resDir stringByAppendingPathComponent:@"pricing.default.json"];
    if (![[NSFileManager defaultManager] fileExistsAtPath:pricingPath] &&
        [[NSFileManager defaultManager] fileExistsAtPath:defaultPricing]) {
        [[NSFileManager defaultManager] copyItemAtPath:defaultPricing toPath:pricingPath error:nil];
    }

    NSString *savedStyle = [[NSUserDefaults standardUserDefaults] stringForKey:@"barStyleV2"];
    self.barStyle = savedStyle.length > 0 ? savedStyle : @"compact_month";
    NSString *savedScope = [[NSUserDefaults standardUserDefaults] stringForKey:@"barScopeV2"];
    self.barScope = savedScope.length > 0 ? savedScope : @"all";
    NSString *savedLang = [[NSUserDefaults standardUserDefaults] stringForKey:@"uiLangV2"];
    if (savedLang.length > 0) {
        self.uiLang = savedLang;
    } else {
        NSString *pref = [[NSLocale preferredLanguages] firstObject] ?: @"en";
        self.uiLang = [pref hasPrefix:@"zh"] ? @"zh" : @"en";
    }
    self.showInDock = [[NSUserDefaults standardUserDefaults] boolForKey:@"showInDock"];

    if (self.showInDock) {
        [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    }

    NSString *statusName = @"AIUsageHub";
    NSUserDefaults *defaults = [NSUserDefaults standardUserDefaults];
    // Seed a position near the right edge. AppKit then saves any manual move.
    NSString *positionKey = [@"NSStatusItem Preferred Position " stringByAppendingString:statusName];
    if (![defaults objectForKey:positionKey]) {
        [defaults setInteger:0 forKey:positionKey];
    }
    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:compactStatusWidth];
    self.statusItem.autosaveName = statusName;
    self.statusItem.visible = YES;
    NSStatusBarButton *statusButton = self.statusItem.button;
    statusButton.font = [NSFont monospacedDigitSystemFontOfSize:12.0 weight:NSFontWeightMedium];
    NSImage *bolt = [NSImage imageWithSystemSymbolName:@"chart.bar.fill" accessibilityDescription:@"AI Usage Hub"];
    statusButton.image = [bolt imageWithSymbolConfiguration:
        [NSImageSymbolConfiguration configurationWithPointSize:12 weight:NSFontWeightMedium scale:NSImageSymbolScaleMedium]];
    statusButton.image.template = YES;
    statusButton.imagePosition = NSImageOnly;
    statusButton.toolTip = @"AI Usage Hub";
    statusButton.target = self;
    statusButton.action = @selector(toggleUI:);
    self.dashboardHeight = initialDashboardHeight;
    [[NSNotificationCenter defaultCenter] addObserver:self selector:@selector(screenParametersDidChange:)
        name:NSApplicationDidChangeScreenParametersNotification object:NSApp];

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    [cfg.userContentController addScriptMessageHandler:self name:@"bridge"];

    self.webView = [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, dashboardWidth, initialDashboardHeight) configuration:cfg];
    self.webView.navigationDelegate = self;
    [self.webView setValue:@(NO) forKey:@"drawsBackground"];

    NSString *htmlPath = [self.resDir stringByAppendingPathComponent:@"dashboard.html"];
    NSURL *htmlURL = [NSURL fileURLWithPath:htmlPath];
    [self.webView loadFileURL:htmlURL allowingReadAccessToURL:[NSURL fileURLWithPath:self.resDir]];

    NSViewController *vc = [[NSViewController alloc] init];
    vc.view = [[NSView alloc] initWithFrame:self.webView.frame];
    [self attachDashboardToView:vc.view];

    self.popover = [[NSPopover alloc] init];
    self.popover.behavior = NSPopoverBehaviorTransient;
    self.popover.animates = YES;
    self.popover.contentViewController = vc;
    [self resizeDashboard];

    [self refreshDataWithSync:NO];
    self.timer = [NSTimer scheduledTimerWithTimeInterval:25.0
                                                  target:self
                                                selector:@selector(timerTick)
                                                userInfo:nil
                                                 repeats:YES];

    BOOL autoPresent = [[[NSProcessInfo processInfo] arguments] containsObject:@"--present"];
    if (autoPresent) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.55 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            [self presentDashboard];
        });
    }
}

- (void)timerTick {
    [self refreshDataWithSync:NO];
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)flag {
    [self presentDashboard];
    return YES;
}

- (BOOL)isStatusItemVisibleOnBar {
    NSStatusBarButton *button = self.statusItem.button;
    NSWindow *anchor = button.window;
    if (!self.statusItem.isVisible || !anchor.isVisible) return NO;
    if (anchor.occlusionState & NSWindowOcclusionStateVisible) return YES;

    // The status window can lack the normal occlusion bit. Check the button
    // itself, since the surrounding window can extend beyond the menu bar.
    NSPoint center = NSMakePoint(NSMidX(button.bounds), NSMidY(button.bounds));
    center = [anchor convertPointToScreen:[button convertPoint:center toView:nil]];
    for (NSScreen *screen in NSScreen.screens) {
        if (screen.safeAreaInsets.top > 0) {
            if (NSPointInRect(center, screen.auxiliaryTopLeftArea)
                || NSPointInRect(center, screen.auxiliaryTopRightArea)) return YES;
        } else {
            NSRect frame = screen.frame;
            CGFloat barHeight = NSStatusBar.systemStatusBar.thickness;
            NSRect top = NSMakeRect(NSMinX(frame), NSMaxY(frame) - barHeight, NSWidth(frame), barHeight);
            if (NSPointInRect(center, top)) return YES;
        }
    }
    return NO;
}

- (void)screenParametersDidChange:(NSNotification *)notification {
    self.compactStatusItem = NO;
    [self updateMenuBarTitle];
    [self resizeDashboard];
}

- (void)toggleUI:(id)sender {
    if (self.popover.isShown) {
        [self.popover performClose:sender];
        return;
    }
    // A click on the status button proves its anchor is currently available.
    [self refreshDataWithSync:NO];
    [self showDashboardPopover];
}

- (void)showDashboardPopover {
    self.statusOccluded = NO;
    [self.fallbackWindow orderOut:nil];
    if (!self.showInDock && NSApp.activationPolicy != NSApplicationActivationPolicyAccessory) {
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    }
    [self attachDashboardToView:self.popover.contentViewController.view];
    [self resizeDashboard];
    [self pushToWebView];
    NSStatusBarButton *button = self.statusItem.button;
    if (!self.popover.isShown && button.window) {
        [self.popover showRelativeToRect:button.bounds ofView:button preferredEdge:NSRectEdgeMinY];
    }
}

- (void)useCompactStatusItem {
    self.compactStatusItem = YES;
    self.statusItem.length = compactStatusWidth;
    self.statusItem.button.title = @"";
    self.statusItem.button.imagePosition = NSImageOnly;
}

- (void)presentDashboard {
    [self refreshDataWithSync:NO];

    // Try the narrow icon before opening a separate window.
    if (![self isStatusItemVisibleOnBar]) {
        [self useCompactStatusItem];
    }

    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.20 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        if ([self isStatusItemVisibleOnBar] && self.statusItem.button.window) {
            [self showDashboardPopover];
            if (!self.popover.isShown) {
                [self showFallbackDashboard];
            }
        } else {
            [self showFallbackDashboard];
        }
    });
}

- (void)showFallbackDashboard {
    self.statusOccluded = YES;
    // Keep the fallback accessible in the Dock for this session.
    if (NSApp.activationPolicy != NSApplicationActivationPolicyRegular) {
        [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    }
    [self showFallbackWindow];
    [self pushToWebView];
}

- (void)resizeDashboard {
    NSScreen *menuScreen = self.statusItem.button.window.screen ?: [NSScreen mainScreen];
    CGFloat popoverMaximum = menuScreen ? NSHeight(menuScreen.visibleFrame) - 24.0 : self.dashboardHeight;
    CGFloat popoverHeight = MIN(self.dashboardHeight, MAX(180.0, popoverMaximum));
    if (fabs(self.popover.contentSize.height - popoverHeight) >= 1.0) {
        self.popover.contentSize = NSMakeSize(dashboardWidth, popoverHeight);
    }

    NSWindow *window = self.fallbackWindow;
    if (!window) return;
    NSScreen *screen = window.screen ?: [NSScreen mainScreen];
    NSRect oldFrame = window.frame;
    NSRect content = [window contentRectForFrameRect:oldFrame];
    CGFloat chromeHeight = NSHeight(oldFrame) - NSHeight(content);
    CGFloat maximum = screen ? NSHeight(screen.visibleFrame) - chromeHeight - 20.0 : self.dashboardHeight;
    CGFloat height = MIN(self.dashboardHeight, MAX(180.0, maximum));
    if (fabs(NSHeight(content) - height) < 1.0) return;
    content.size.height = height;
    NSRect frame = [window frameRectForContentRect:content];
    CGFloat top = NSMaxY(oldFrame);
    if (screen) {
        NSRect visible = screen.visibleFrame;
        top = MIN(NSMaxY(visible) - 8.0, MAX(top, NSMinY(visible) + NSHeight(frame) + 8.0));
    }
    frame.origin.y = top - NSHeight(frame);
    [window setFrame:frame display:window.isVisible animate:NO];
}

- (void)attachDashboardToView:(NSView *)hostView {
    if (self.webView.superview != hostView) {
        [self.webView removeFromSuperview];
        [hostView addSubview:self.webView];
    }
    self.webView.frame = hostView.bounds;
    self.webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
}

- (void)showFallbackWindow {
    if (self.popover.isShown) {
        [self.popover performClose:nil];
    }
    if (!self.fallbackWindow) {
        NSRect frame = NSMakeRect(0, 0, dashboardWidth, initialDashboardHeight);
        NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable;
        self.fallbackWindow = [[NSWindow alloc] initWithContentRect:frame
                                                          styleMask:style
                                                            backing:NSBackingStoreBuffered
                                                              defer:NO];
        self.fallbackWindow.releasedWhenClosed = NO;
        self.fallbackWindow.level = NSFloatingWindowLevel;

        NSScreen *screen = [NSScreen mainScreen];
        if (screen) {
            NSRect vf = screen.visibleFrame;
            NSPoint topRight = NSMakePoint(NSMaxX(vf) - NSWidth(self.fallbackWindow.frame) - 18.0,
                NSMaxY(vf) - NSHeight(self.fallbackWindow.frame) - 8.0);
            [self.fallbackWindow setFrameOrigin:topRight];
        } else {
            [self.fallbackWindow center];
        }
    }
    self.fallbackWindow.title = [self.uiLang isEqualToString:@"en"] ? @"AI Coding Usage Hub" : @"AI 编程全平台看板";
    [self attachDashboardToView:self.fallbackWindow.contentView];
    [self resizeDashboard];
    [self.fallbackWindow makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    self.pageLoaded = YES;
    [self pushToWebView];
}

- (NSURL *)engineInterpreterURL {
    NSFileManager *fm = [NSFileManager defaultManager];
    NSArray<NSString *> *candidates = @[
        [self.resDir stringByAppendingPathComponent:@"Runtime/arm64/bin/python3"],
        [self.resDir stringByAppendingPathComponent:@"Runtime/x86_64/bin/python3"],
        [self.resDir stringByAppendingPathComponent:@"Runtime/bin/python3"],
        @"/usr/bin/python3",
        @"/opt/homebrew/bin/python3",
        @"/usr/local/bin/python3",
    ];
    for (NSString *path in candidates) {
        if ([fm isExecutableFileAtPath:path]) {
            return [NSURL fileURLWithPath:path];
        }
    }
    return [NSURL fileURLWithPath:@"/usr/bin/python3"];
}

- (BOOL)isLaunchAtLoginEnabled {
    NSString *plistPath = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/LaunchAgents/io.github.ai-usage-hub.plist"];
    return [[NSFileManager defaultManager] fileExistsAtPath:plistPath];
}

- (BOOL)isDashboardVisible {
    return self.popover.isShown || (self.fallbackWindow && self.fallbackWindow.isVisible);
}

- (void)refreshDataWithSync:(BOOL)forceSync {
    if (self.engineInFlight) {
        if (forceSync) self.pendingForceSync = YES;
        return;
    }
    self.engineInFlight = YES;
    NSString *scriptPath = [self.resDir stringByAppendingPathComponent:@"engine.py"];
    NSString *dataDir = self.dataDir;
    NSString *launchFlag = [self isLaunchAtLoginEnabled] ? @"1" : @"0";
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSDictionary *parsedJson = nil;
        @try {
            NSTask *task = [[NSTask alloc] init];
            task.executableURL = [self engineInterpreterURL];
            task.arguments = forceSync ? @[@"-B", scriptPath, @"--sync-or"] : @[@"-B", scriptPath];
            NSMutableDictionary *env = [[[NSProcessInfo processInfo] environment] mutableCopy];
            env[@"AI_USAGE_HUB_DATA_DIR"] = dataDir;
            env[@"AI_USAGE_HUB_LAUNCH_AT_LOGIN"] = launchFlag;
            if (!env[@"SSL_CERT_FILE"] && [[NSFileManager defaultManager] fileExistsAtPath:@"/etc/ssl/cert.pem"]) {
                env[@"SSL_CERT_FILE"] = @"/etc/ssl/cert.pem";
            }
            task.environment = env;

            NSPipe *pipe = [NSPipe pipe];
            task.standardOutput = pipe;
            task.standardError = [NSPipe pipe];

            if ([task launchAndReturnError:nil]) {
                NSData *outData = [[pipe fileHandleForReading] readDataToEndOfFile];
                [task waitUntilExit];
                if (outData.length > 0) {
                    id obj = [NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
                    if ([obj isKindOfClass:[NSDictionary class]]) parsedJson = obj;
                }
            }
        } @finally {
            dispatch_async(dispatch_get_main_queue(), ^{
                self.engineInFlight = NO;
                if (parsedJson) {
                    self.latestPayload = parsedJson;
                    [self updateMenuBarTitle];
                    if ([self isDashboardVisible]) {
                        [self pushToWebView];
                    }
                }
                if (self.pendingForceSync) {
                    self.pendingForceSync = NO;
                    [self refreshDataWithSync:YES];
                }
            });
        }
    });
}

- (void)updateMenuBarTitle {
    if (!self.latestPayload || !self.statusItem.button) return;
    NSDictionary *scopes = self.latestPayload[@"scopes"];
    NSDictionary *scObj = scopes[self.barScope] ?: scopes[@"all"];
    NSDictionary *ranges = scObj[@"ranges"] ?: self.latestPayload[@"ranges"];

    double today = [ranges[@"today"][@"actualUSD"] doubleValue];
    double h24   = [ranges[@"24h"][@"actualUSD"] doubleValue];
    double month = [ranges[@"month"][@"actualUSD"] doubleValue];
    BOOL isEn = [self.uiLang isEqualToString:@"en"];

    NSArray<NSDictionary *> *parts = nil;
    if ([self.barStyle isEqualToString:@"compact_today"]) {
        parts = @[@{@"value": AUHFormatUSD(today)}];
    } else if ([self.barStyle isEqualToString:@"compact_24h"]) {
        parts = @[@{@"value": AUHFormatUSD(h24)}];
    } else if ([self.barStyle isEqualToString:@"today_month"]) {
        parts = @[@{@"label": isEn ? @"D" : @"日", @"value": AUHFormatUSD(today)},
                  @{@"label": isEn ? @"M" : @"月", @"value": AUHFormatUSD(month)}];
    } else {
        parts = @[@{@"value": AUHFormatUSD(month)}];
    }
    NSMutableArray<NSString *> *plainParts = [NSMutableArray array];
    for (NSDictionary *part in parts) {
        NSString *label = part[@"label"];
        [plainParts addObject:[NSString stringWithFormat:@"%@$%@",
            label.length > 0 ? [label stringByAppendingString:@" "] : @"", part[@"value"]]];
    }
    NSString *txt = [plainParts componentsJoinedByString:@" · "];
    NSStatusBarButton *button = self.statusItem.button;
    button.toolTip = [NSString stringWithFormat:@"AI Usage Hub · %@", txt];
    if (self.fallbackWindow) {
        self.fallbackWindow.title = isEn ? @"AI Coding Usage Hub" : @"AI 编程全平台看板";
    }
    if (self.compactStatusItem || [self.barStyle isEqualToString:@"icon_only"]) {
        [self useCompactStatusItem];
        return;
    }

    self.statusItem.length = NSVariableStatusItemLength;
    button.imagePosition = NSNoImage;
    button.attributedTitle = AUHMenuBarTitle(parts);
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.18 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        if (!self.compactStatusItem && ![self isStatusItemVisibleOnBar]) {
            [self useCompactStatusItem];
        }
    });
}

- (void)pushToWebView {
    if (!self.pageLoaded || !self.latestPayload) return;
    NSArray *args = @[
        self.latestPayload,
        self.barStyle ?: @"compact_month",
        @(self.showInDock),
        @(self.statusOccluded),
        self.barScope ?: @"all",
        self.uiLang ?: @"en"
    ];
    NSData *data = [NSJSONSerialization dataWithJSONObject:args options:0 error:nil];
    if (!data) return;
    NSString *argsJson = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    NSString *js = [NSString stringWithFormat:@"window.updateDashboard && window.updateDashboard.apply(window, %@);", argsJson];
    [self.webView evaluateJavaScript:js completionHandler:nil];
}

- (void)openXaiCSV {
    if (self.xaiImportInProgress) return;
    self.xaiImportInProgress = YES;
    BOOL isEnglish = [self.uiLang isEqualToString:@"en"];
    NSOpenPanel *panel = [NSOpenPanel openPanel];
    panel.allowsMultipleSelection = NO;
    panel.canChooseDirectories = NO;
    panel.canChooseFiles = YES;
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    panel.allowedFileTypes = @[@"csv"];
#pragma clang diagnostic pop
    panel.title = isEnglish ? @"Import xAI usage" : @"导入 xAI 用量";
    panel.prompt = isEnglish ? @"Import" : @"导入";
    panel.message = isEnglish ? @"Choose the xAI unified usage CSV."
                               : @"请选择 xAI 统一用量 CSV。";
    [NSApp activateIgnoringOtherApps:YES];
    [panel beginWithCompletionHandler:^(NSModalResponse response) {
        NSString *csvPath = panel.URL.path;
        if (response != NSModalResponseOK || !csvPath) {
            self.xaiImportInProgress = NO;
            [self presentDashboard];
            return;
        }
        NSString *engine = [self.resDir stringByAppendingPathComponent:@"engine.py"];
        NSString *dataDir = self.dataDir;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            NSTask *task = [[NSTask alloc] init];
            task.executableURL = [self engineInterpreterURL];
            task.arguments = @[@"-I", @"-B", engine, @"--import-xai-csv", csvPath];
            NSMutableDictionary *env = [[[NSProcessInfo processInfo] environment] mutableCopy];
            env[@"AI_USAGE_HUB_DATA_DIR"] = dataDir;
            if (!env[@"SSL_CERT_FILE"] && [[NSFileManager defaultManager] fileExistsAtPath:@"/etc/ssl/cert.pem"]) {
                env[@"SSL_CERT_FILE"] = @"/etc/ssl/cert.pem";
            }
            task.environment = env;
            NSPipe *pipe = [NSPipe pipe];
            task.standardOutput = pipe;
            task.standardError = [NSFileHandle fileHandleWithNullDevice];
            NSError *launchError = nil;
            NSDictionary *result = nil;
            BOOL success = NO;
            if ([task launchAndReturnError:&launchError]) {
                NSData *output = [[pipe fileHandleForReading] readDataToEndOfFile];
                [task waitUntilExit];
                id decoded = output.length ? [NSJSONSerialization JSONObjectWithData:output options:0 error:nil] : nil;
                if ([decoded isKindOfClass:[NSDictionary class]]) {
                    result = decoded;
                    success = task.terminationStatus == 0 && result[@"imported"] != nil;
                }
            }
            dispatch_async(dispatch_get_main_queue(), ^{
                self.xaiImportInProgress = NO;
                NSAlert *alert = [NSAlert new];
                if (success) {
                    alert.messageText = isEnglish ? @"xAI CSV imported" : @"xAI CSV 导入完成";
                    long inserted = [result[@"imported"] integerValue];
                    long duplicates = [result[@"duplicate"] integerValue];
                    long skipped = [result[@"other"] integerValue] + [result[@"nonToken"] integerValue];
                    alert.informativeText = [NSString stringWithFormat:
                        isEnglish ? @"%ld new token records, %ld already imported, %ld without supported token counts."
                                  : @"新增 %ld 条 token 记录，%ld 条已导入，%ld 条无可导入的 token。",
                        inserted, duplicates, skipped];
                } else {
                    alert.messageText = isEnglish ? @"xAI CSV import failed" : @"xAI CSV 导入失败";
                    alert.informativeText = result[@"error"] ?: launchError.localizedDescription ?:
                        (isEnglish ? @"The usage engine returned no result." : @"统计引擎未返回导入结果。");
                }
                [alert runModal];
                [self presentDashboard];
            });
        });
    }];
}

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    if (!message.frameInfo.isMainFrame) return;
    if (![message.body isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *body = message.body;
    NSString *action = body[@"action"];

    if ([action isEqualToString:@"dashboardHeight"]) {
        NSNumber *number = [body[@"value"] isKindOfClass:[NSNumber class]] ? body[@"value"] : nil;
        CGFloat height = ceil(number.doubleValue);
        if (height >= 100.0 && height <= 10000.0 && fabs(self.dashboardHeight - height) >= 1.0) {
            self.dashboardHeight = height;
            [self resizeDashboard];
        }
    } else if ([action isEqualToString:@"refresh"]) {
        [self refreshDataWithSync:NO];
    } else if ([action isEqualToString:@"syncOpenRouter"]) {
        [self refreshDataWithSync:YES];
    } else if ([action isEqualToString:@"setLang"]) {
        NSString *val = body[@"value"];
        if ([val isKindOfClass:[NSString class]] && val.length > 0) {
            self.uiLang = val;
            [[NSUserDefaults standardUserDefaults] setObject:val forKey:@"uiLangV2"];
            [self updateMenuBarTitle];
        }
    } else if ([action isEqualToString:@"setBarStyle"]) {
        NSString *val = body[@"value"];
        if ([val isKindOfClass:[NSString class]] && val.length > 0) {
            self.barStyle = val;
            self.compactStatusItem = NO;
            [[NSUserDefaults standardUserDefaults] setObject:val forKey:@"barStyleV2"];
            [self updateMenuBarTitle];
        }
    } else if ([action isEqualToString:@"setBarScope"]) {
        NSString *val = body[@"value"];
        if ([val isKindOfClass:[NSString class]] && val.length > 0) {
            self.barScope = val;
            [[NSUserDefaults standardUserDefaults] setObject:val forKey:@"barScopeV2"];
            [self updateMenuBarTitle];
        }
    } else if ([action isEqualToString:@"setShowInDock"]) {
        BOOL show = [body[@"value"] boolValue];
        self.showInDock = show;
        [[NSUserDefaults standardUserDefaults] setBool:show forKey:@"showInDock"];
        [NSApp setActivationPolicy:show ? NSApplicationActivationPolicyRegular : NSApplicationActivationPolicyAccessory];
        if (show) [NSApp activateIgnoringOtherApps:YES];
    } else if ([action isEqualToString:@"setLaunchAtLogin"]) {
        BOOL enabled = [body[@"value"] boolValue];
        [self setLaunchAtLogin:enabled];
        [self refreshDataWithSync:NO];
    } else if ([action isEqualToString:@"importXaiCsv"]) {
        if (message.frameInfo.isMainFrame) [self openXaiCSV];
    } else if ([action isEqualToString:@"openPricing"]) {
        NSString *p = [self.dataDir stringByAppendingPathComponent:@"pricing.json"];
        [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:p]];
    } else if ([action isEqualToString:@"openReport"] || [action isEqualToString:@"openXaiEvents"]) {
        BOOL wantXaiAnchor = [action isEqualToString:@"openXaiEvents"];
        NSString *scriptPath = [self.resDir stringByAppendingPathComponent:@"engine.py"];
        NSURL *interpURL = [self engineInterpreterURL];
        NSString *dataDir = self.dataDir;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            NSTask *task = [[NSTask alloc] init];
            task.executableURL = interpURL;
            task.arguments = @[@"-B", scriptPath, @"--html"];
            NSMutableDictionary *env = [[[NSProcessInfo processInfo] environment] mutableCopy];
            env[@"AI_USAGE_HUB_DATA_DIR"] = dataDir;
            if (!env[@"SSL_CERT_FILE"] && [[NSFileManager defaultManager] fileExistsAtPath:@"/etc/ssl/cert.pem"]) {
                env[@"SSL_CERT_FILE"] = @"/etc/ssl/cert.pem";
            }
            task.environment = env;
            task.standardOutput = [NSPipe pipe];
            task.standardError = [NSPipe pipe];
            if ([task launchAndReturnError:nil]) {
                [task waitUntilExit];
            }
            dispatch_async(dispatch_get_main_queue(), ^{
                NSString *rep = [dataDir stringByAppendingPathComponent:@"usage_report.html"];
                NSURLComponents *url = [NSURLComponents componentsWithURL:[NSURL fileURLWithPath:rep]
                                                       resolvingAgainstBaseURL:NO];
                if (wantXaiAnchor) url.fragment = @"xai-events";
                [[NSWorkspace sharedWorkspace] openURL:url.URL];
            });
        });
    } else if ([action isEqualToString:@"quit"]) {
        [NSApp terminate:nil];
    }
}

- (void)setLaunchAtLogin:(BOOL)enabled {
    NSString *plistPath = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/LaunchAgents/io.github.ai-usage-hub.plist"];
    NSFileManager *fm = [NSFileManager defaultManager];
    if (enabled) {
        NSString *execPath = [[NSBundle mainBundle] executablePath] ?: @"/Applications/AIUsageHub.app/Contents/MacOS/AIUsageHub";
        NSDictionary *dict = @{
            @"Label": @"io.github.ai-usage-hub",
            @"ProgramArguments": @[execPath],
            @"RunAtLoad": @YES,
            @"KeepAlive": @NO,
        };
        NSData *plistData = [NSPropertyListSerialization dataWithPropertyList:dict
                                                                       format:NSPropertyListXMLFormat_v1_0
                                                                      options:0
                                                                        error:nil];
        if (plistData) {
            [fm createDirectoryAtPath:[plistPath stringByDeletingLastPathComponent]
          withIntermediateDirectories:YES
                           attributes:nil
                                error:nil];
            [plistData writeToFile:plistPath atomically:YES];
        }
    } else {
        [fm removeItemAtPath:plistPath error:nil];
    }
}

@end

int main(int argc, const char * argv[]) {
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        AppDelegate *delegate = [[AppDelegate alloc] init];
        app.delegate = delegate;
        [app run];
    }
    return 0;
}
