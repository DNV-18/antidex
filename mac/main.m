#import <AppKit/AppKit.h>
#import <ServiceManagement/ServiceManagement.h>
#import <WebKit/WebKit.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#include <math.h>
#include <signal.h>
#import "AppUpdates.h"
#import "UpdateInstaller.h"
#import "CodexSkill.h"
#import "CodexStyle.h"
#import "QuotaAlerts.h"
#import "MarkdownRenderer.h"
#import "RuntimeSetup.h"

static const CGFloat PanelWidth = 408;
static const CGFloat DefaultPanelHeight = 580;

@interface MeterSurface : NSViewController
@property (strong) WKWebView *web;
@property (strong) WKNavigation *navigation;
@property (copy) NSString *pendingCommand;
@property (strong) NSStackView *placeholder;
@property (strong) NSTextField *message;
- (instancetype)initWithOwner:(id<WKNavigationDelegate, WKScriptMessageHandler>)owner
                      isPanel:(BOOL)isPanel;
- (void)showMessage:(NSString *)message;
- (void)detach;
@end

@implementation MeterSurface
- (instancetype)initWithOwner:(id<WKNavigationDelegate, WKScriptMessageHandler>)owner isPanel:(BOOL)isPanel {
    self = [super initWithNibName:nil bundle:nil];
    if (!self) return nil;
    self.view = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, isPanel ? PanelWidth : 680,
                                                         isPanel ? DefaultPanelHeight : 540)];
    WKWebViewConfiguration *config = [WKWebViewConfiguration new];
    config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
    [config.userContentController addScriptMessageHandler:owner name:@"antidex"];
    self.web = [[WKWebView alloc] initWithFrame:self.view.bounds configuration:config];
    self.web.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.web.navigationDelegate = owner;
    [self.view addSubview:self.web];
    self.message = [NSTextField wrappingLabelWithString:@"正在连接本地采集服务…"];
    self.message.alignment = NSTextAlignmentCenter;
    self.message.textColor = NSColor.secondaryLabelColor;
    NSButton *retry = [NSButton buttonWithTitle:@"重试" target:owner action:@selector(connect)];
    NSButton *setup = [NSButton buttonWithTitle:@"检查环境…" target:owner action:@selector(showSetup:)];
    NSButton *quit = [NSButton buttonWithTitle:@"退出" target:NSApp action:@selector(terminate:)];
    NSStackView *actions = [NSStackView stackViewWithViews:@[retry, setup, quit]];
    self.placeholder = [NSStackView stackViewWithViews:@[self.message, actions]];
    self.placeholder.orientation = NSUserInterfaceLayoutOrientationVertical;
    self.placeholder.spacing = 14;
    self.placeholder.translatesAutoresizingMaskIntoConstraints = NO;
    [self.view addSubview:self.placeholder];
    [NSLayoutConstraint activateConstraints:@[
        [self.placeholder.centerXAnchor constraintEqualToAnchor:self.view.centerXAnchor],
        [self.placeholder.centerYAnchor constraintEqualToAnchor:self.view.centerYAnchor],
        [self.placeholder.widthAnchor constraintLessThanOrEqualToAnchor:self.view.widthAnchor constant:-32]
    ]];
    self.web.hidden = YES;
    return self;
}
- (void)showMessage:(NSString *)message {
    self.web.hidden = message != nil;
    self.placeholder.hidden = message == nil;
    if (message) self.message.stringValue = message;
}
- (void)detach {
    [self.web.configuration.userContentController removeScriptMessageHandlerForName:@"antidex"];
    self.web.navigationDelegate = nil;
    [self.web stopLoading];
}
@end

@interface MenuContent : NSView
@property (strong) NSImage *icon;
@property (nonatomic, strong) NSImage *replicaIcon;
@property (strong) NSFont *font;
@property (copy) NSString *text;
@end

@implementation MenuContent
- (NSImage *)replicaIcon {
    if (_replicaIcon) return _replicaIcon;
    NSBitmapImageRep *bitmap = [NSBitmapImageRep imageRepWithData:self.icon.TIFFRepresentation];
    if (!bitmap.hasAlpha || bitmap.samplesPerPixel != 4 || bitmap.bitsPerSample != 8 ||
        (bitmap.bitmapFormat & NSBitmapFormatAlphaFirst)) return self.icon;
    BOOL premultiplied = !(bitmap.bitmapFormat & NSBitmapFormatAlphaNonpremultiplied);
    for (NSInteger row = 0; row < bitmap.pixelsHigh; row++) {
        for (NSInteger column = 0; column < bitmap.pixelsWide; column++) {
            NSUInteger pixel[4];
            [bitmap getPixel:pixel atX:column y:row];
            if (!pixel[3]) continue;
            CGFloat scale = premultiplied ? pixel[3] / 255.0 : 1;
            CGFloat peak = MAX(pixel[0], MAX(pixel[1], pixel[2])) / scale;
            CGFloat low = MIN(pixel[0], MIN(pixel[1], pixel[2])) / scale;
            CGFloat star = MIN(1, MAX(0, (peak - low - 22) / 30));
            CGFloat rim = MIN(1, MAX(0, (peak - 75) / 65));
            CGFloat opacity = 1 - (1 - star) * (0.78 - 0.58 * rim);
            for (NSInteger channel = 0; channel < 3; channel++) {
                CGFloat value = MAX(0, pixel[channel] - 46 * star * scale);
                pixel[channel] = lround(value * (premultiplied ? opacity : 1));
            }
            pixel[3] = lround(pixel[3] * opacity);
            [bitmap setPixel:pixel atX:column y:row];
        }
    }
    _replicaIcon = [[NSImage alloc] initWithSize:self.icon.size];
    [_replicaIcon addRepresentation:bitmap];
    return _replicaIcon;
}

- (NSView *)hitTest:(NSPoint)point {
    return nil;
}

- (void)viewDidChangeEffectiveAppearance {
    [super viewDidChangeEffectiveAppearance];
    self.needsDisplay = YES;
}

- (void)drawRect:(NSRect)dirtyRect {
    BOOL replica = NSScreen.screens.count > 1 && [self.effectiveAppearance.name isEqual:NSAppearanceNameDarkAqua];
    NSImage *icon = replica ? self.replicaIcon : self.icon;
    CGFloat center = NSMidY(self.bounds);
    [icon drawAtPoint:NSMakePoint(5, round(center - icon.size.height / 2))
             fromRect:NSZeroRect operation:NSCompositingOperationSourceOver fraction:1];
    if (!self.text.length) return;
    NSDictionary *attributes = @{NSFontAttributeName: self.font, NSForegroundColorAttributeName: NSColor.controlTextColor};
    NSSize size = [self.text sizeWithAttributes:attributes];
    [self.text drawAtPoint:NSMakePoint(round(NSWidth(self.bounds) - size.width - 5), round(center - size.height / 2))
            withAttributes:attributes];
}
@end

@interface Monitor : NSObject <NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate,
                              WKScriptMessageHandler, NSPopoverDelegate>
@property (strong) NSStatusItem *item;
@property (strong) MenuContent *menuContent;
@property (strong) AppUpdates *updates;
@property (strong) UpdateInstaller *installer;
@property (strong) CodexSkill *skill;
@property (copy) NSString *skillError;
@property (strong) CodexStyle *style;
@property (copy) NSString *stylePath;
@property (copy) NSString *styleError;
@property (strong) RuntimeSetup *setup;
@property BOOL showUpdateResult;
@property (strong) QuotaAlerts *quotaAlerts;
@property (strong) NSPopover *popover;
@property (strong) MeterSurface *panel;
@property (strong) NSWindow *settingsWindow;
@property (strong) MeterSurface *settings;
@property (strong) NSWindow *turnWindow;
@property (strong) MeterSurface *turn;
@property (copy) NSDictionary *selectedTurn;
@property (strong) NSURLSession *client;
@property (strong) NSTask *child;
@property (copy) NSString *resetKey;
@property (copy) NSString *detailKey;
@property (strong) NSURL *address;
@property (strong) NSTimer *retry;
@property (strong) NSTimer *statusTimer;
@property (strong) NSURLSessionDataTask *statusRequest;
@property (strong) id panelEventMonitor;
@property (nonatomic, copy) NSString *connectionMessage;
@property double retryDelay;
@property NSUInteger statusRevision;
@property NSUInteger presentationRevision;
@property NSTimeInterval dismissedByStatusClick;
@property BOOL connecting, quitting, waitingForQuitSave;
@property BOOL panelVisible, panelWasPresented;
@property BOOL exporting;
@end

@implementation Monitor
- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
    self.retryDelay = 3;
    self.quotaAlerts = [QuotaAlerts new];
    self.connectionMessage = @"正在检查运行环境…";
    NSURLSessionConfiguration *config = NSURLSessionConfiguration.ephemeralSessionConfiguration;
    config.connectionProxyDictionary = @{};
    self.client = [NSURLSession sessionWithConfiguration:config];
    self.item = [NSStatusBar.systemStatusBar statusItemWithLength:NSVariableStatusItemLength];
    NSImage *icon = [[NSImage alloc] initWithContentsOfURL:[NSBundle.mainBundle URLForResource:@"MenuIcon" withExtension:@"png"]];
    icon.size = NSMakeSize(18, 18);
    icon.template = NO;
    NSStatusBarButton *button = self.item.button;
    self.menuContent = [[MenuContent alloc] initWithFrame:button.bounds];
    self.menuContent.icon = icon;
    self.menuContent.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.menuContent.font = button.font ?: [NSFont menuBarFontOfSize:0];
    [button addSubview:self.menuContent];
    [self setMenuText:@""];
    button.toolTip = @"Antidex 用量监测";
    [button setAccessibilityLabel:@"Antidex 用量监测"];
    button.target = self;
    button.action = @selector(togglePanel:);
    // Let the button finish the right click before the menu starts tracking.
    // Otherwise the menu can consume mouse-up and the next left click is lost.
    [button sendActionOn:NSEventMaskLeftMouseDown | NSEventMaskRightMouseUp];

    NSMenu *main = [NSMenu new];
    NSMenu *app = [[NSMenu alloc] initWithTitle:@"Antidex"];
    [app addItemWithTitle:@"设置…" action:@selector(openSettings:) keyEquivalent:@","].target = self;
    [app addItemWithTitle:@"关闭" action:@selector(closeActive:) keyEquivalent:@"w"].target = self;
    [app addItemWithTitle:@"退出 Antidex" action:@selector(terminate:) keyEquivalent:@"q"].target = NSApp;
    [main addItemWithTitle:@"Antidex" action:nil keyEquivalent:@""].submenu = app;
    NSMenu *edit = [[NSMenu alloc] initWithTitle:@"编辑"];
    [edit addItemWithTitle:@"剪切" action:@selector(cut:) keyEquivalent:@"x"];
    [edit addItemWithTitle:@"复制" action:@selector(copy:) keyEquivalent:@"c"];
    [edit addItemWithTitle:@"粘贴" action:@selector(paste:) keyEquivalent:@"v"];
    [edit addItemWithTitle:@"全选" action:@selector(selectAll:) keyEquivalent:@"a"];
    [main addItemWithTitle:@"编辑" action:nil keyEquivalent:@""].submenu = edit;
    NSApp.mainMenu = main;
    __weak Monitor *owner = self;
    NSURL *source = [NSBundle.mainBundle URLForResource:@"SKILL" withExtension:@"md" subdirectory:@"skills/codex-use"];
    self.skill = [[CodexSkill alloc] initWithHome:NSFileManager.defaultManager.homeDirectoryForCurrentUser
                                          source:source defaults:NSUserDefaults.standardUserDefaults];
    NSString *home = NSProcessInfo.processInfo.environment[@"CODEX_HOME"];
    home = (home.length ? home : @"~/.codex").stringByExpandingTildeInPath;
    NSURL *directory = home.isAbsolutePath ? [NSURL fileURLWithPath:home isDirectory:YES] : nil;
    NSURL *styleSource = [NSBundle.mainBundle URLForResource:@"CommunicationStyle" withExtension:@"md"];
    self.style = [[CodexStyle alloc] initWithDirectory:directory source:styleSource defaults:NSUserDefaults.standardUserDefaults];
    self.setup = [RuntimeSetup new];
    self.setup.onChange = ^{ [owner setupChanged]; };
    [self.setup start];

    // GitHub uses the system network settings, separate from the loopback client.
    NSURLSessionConfiguration *github = NSURLSessionConfiguration.ephemeralSessionConfiguration;
    github.HTTPCookieStorage = nil;
    github.URLCredentialStorage = nil;
    github.timeoutIntervalForResource = 20;
    self.updates = [[AppUpdates alloc] initWithVersion:[NSBundle.mainBundle objectForInfoDictionaryKey:@"CFBundleShortVersionString"]
                                              defaults:NSUserDefaults.standardUserDefaults configuration:github];
    self.installer = [[UpdateInstaller alloc] initWithUpdates:self.updates defaults:NSUserDefaults.standardUserDefaults];
    self.installer.onChange = ^{ [owner refreshNativeState]; };
    self.installer.canRestart = ^{
        Monitor *app = owner;
        return (BOOL)(app && !app.quitting && !app.waitingForQuitSave && !app.exporting && !app.setup.busy &&
            !app.popover.shown && !app.turnWindow.visible && !app.settingsWindow.visible &&
            !app.setup.window.visible && !NSApp.modalWindow);
    };
    self.updates.onChange = ^{ [owner updateCheckChanged]; };
    [self.updates start];
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)visible {
    [self showPanel];
    return NO;
}

- (NSString *)dataDirectory {
    NSString *override = NSProcessInfo.processInfo.environment[@"ANTIDEX_HOME"];
    if (override.length) return override.stringByExpandingTildeInPath;
    NSURL *support = [NSFileManager.defaultManager URLsForDirectory:NSApplicationSupportDirectory
                                                         inDomains:NSUserDomainMask].firstObject;
    return [support URLByAppendingPathComponent:@"Antidex"].path;
}

- (void)setConnectionMessage:(NSString *)message {
    _connectionMessage = [message copy];
    if (self.panelVisible) [self sendPanelVisibility:NO];
    [self.panel.web stopLoading];
    [self.settings.web stopLoading];
    [self.turn.web stopLoading];
    self.panel.navigation = nil;
    self.settings.navigation = nil;
    self.turn.navigation = nil;
    [self.panel showMessage:message];
    [self.settings showMessage:message];
    [self.turn showMessage:message];
}

- (CGFloat)panelHeight:(CGFloat)requested {
    NSScreen *screen = self.item.button.window.screen ?: NSScreen.mainScreen;
    CGFloat available = MAX(160, NSHeight(screen.visibleFrame) - 32);
    return MIN(MAX(240, ceil(requested)), available);
}

- (NSMenu *)statusMenu {
    NSMenu *menu = [[NSMenu alloc] initWithTitle:@"Antidex"];
    void (^addCommand)(NSString *, NSString *) = ^(NSString *title, NSString *command) {
        NSMenuItem *item = [menu addItemWithTitle:title action:@selector(chooseCommand:) keyEquivalent:@""];
        item.target = self;
        item.representedObject = command;
    };
    addCommand(@"查看额度", @"quotas");
    addCommand(@"调用监控", @"monitor");
    addCommand(@"立即同步额度", @"sync");
    [menu addItem:NSMenuItem.separatorItem];
    addCommand(@"额度提醒设置…", @"alerts");
    [menu addItemWithTitle:@"运行环境…" action:@selector(showSetup:) keyEquivalent:@""].target = self;
    [menu addItemWithTitle:@"设置…" action:@selector(openSettings:) keyEquivalent:@","].target = self;
    [menu addItem:NSMenuItem.separatorItem];
    [menu addItemWithTitle:[@"Antidex " stringByAppendingString:self.updates.current] action:nil keyEquivalent:@""];
    NSDictionary *update = self.installer.state;
    if ([update[@"installing"] boolValue]) {
        NSString *message = [update[@"ready"] boolValue] ? @"更新已就绪，关闭窗口后自动重启" : @"正在下载并验证更新…";
        [menu addItemWithTitle:message action:nil keyEquivalent:@""];
    } else if ([update[@"available"] boolValue]) {
        BOOL failed = [update[@"installError"] length] > 0;
        NSString *title = [NSString stringWithFormat:failed ? @"前往 GitHub 下载 %@…" : @"安装更新 %@", update[@"latest"]];
        [menu addItemWithTitle:title action:failed ? @selector(openRelease:) : @selector(installUpdate:) keyEquivalent:@""].target = self;
    }
    BOOL checking = [update[@"checking"] boolValue];
    [menu addItemWithTitle:checking ? @"正在检查更新…" : @"检查更新…"
                    action:checking ? NULL : @selector(checkUpdates:) keyEquivalent:@""].target = self;
    [menu addItem:NSMenuItem.separatorItem];
    [menu addItemWithTitle:@"退出 Antidex" action:@selector(terminate:) keyEquivalent:@"q"].target = NSApp;
    return menu;
}

- (void)showSetup:(id)sender {
    [self closeTurnAndPanel];
    [self.setup show];
}

- (void)applicationDidBecomeActive:(NSNotification *)notification {
    [self.setup refreshAfterInstaller];
}

- (void)setupChanged {
    if (self.quitting) return;
    if (!self.address && !self.connecting) {
        if (self.setup.pythonPath) [self connect];
        else self.connectionMessage = @"未找到可用的 Python 3.9 或更高版本。请点「检查环境」安装。";
    }
    [self refreshNativeState];
}

- (void)openRelease:(id)sender {
    NSURL *url = self.updates.releaseURL;
    if (url) [NSWorkspace.sharedWorkspace openURL:url];
}

- (void)installUpdate:(id)sender {
    [self.installer installAvailableUpdate];
}

- (void)checkUpdates:(id)sender {
    self.showUpdateResult = YES;
    [self.updates check];
}

- (void)refreshNativeState {
    if (self.quitting) return;
    [self sendNativeStateTo:self.settings.web error:nil];
    [self sendNativeStateTo:self.panel.web error:nil];
}

- (void)updateCheckChanged {
    if (self.quitting) return;
    [self.installer checkCompleted];
    [self refreshNativeState];
    NSDictionary *update = self.installer.state;
    if (!self.showUpdateResult || [update[@"checking"] boolValue]) return;
    self.showUpdateResult = NO;
    NSAlert *alert = [NSAlert new];
    NSString *latest = update[@"latest"], *error = update[@"error"];
    BOOL available = !error.length && self.updates.releaseURL;
    if (error.length) alert.messageText = @"检查更新失败";
    else if (available) alert.messageText = [@"发现新版本 " stringByAppendingString:latest];
    else alert.messageText = [latest isEqual:self.updates.current] ? @"已是最新版" : @"当前版本高于最新正式版";
    NSString *detail = error.length ? error : [@"GitHub 最新正式版 " stringByAppendingString:latest];
    BOOL offerInstall = available && ![update[@"installing"] boolValue];
    BOOL failed = [update[@"installError"] length] > 0;
    if (available && !offerInstall) detail = @"更新验证完成并关闭所有窗口后，Antidex 将自动重启。";
    if (available && failed) detail = update[@"installError"];
    alert.informativeText = [NSString stringWithFormat:@"当前版本 %@\n%@", self.updates.current, detail];
    if (offerInstall) [alert addButtonWithTitle:failed ? @"去 GitHub 下载" : @"安装更新"];
    [alert addButtonWithTitle:offerInstall ? @"稍后" : @"好"];
    [NSApp activateIgnoringOtherApps:YES];
    if ([alert runModal] == NSAlertFirstButtonReturn && offerInstall) {
        if (failed) [self openRelease:nil];
        else [self installUpdate:nil];
    }
}

- (void)deliverCommand:(MeterSurface *)surface {
    NSString *command = surface.pendingCommand;
    WKWebView *web = surface.web;
    if (!command || surface.navigation || web.hidden || ![self isSurfaceURL:web.URL web:web]) return;
    surface.pendingCommand = nil;
    [web callAsyncJavaScript:@"window.dispatchEvent(new CustomEvent('antidex-command', {detail: command}));"
                   arguments:@{@"command": command} inFrame:nil inContentWorld:WKContentWorld.pageWorld completionHandler:nil];
}

- (void)chooseCommand:(NSMenuItem *)item {
    NSString *command = item.representedObject;
    // Let the menu finish tracking before making a transient popover key.
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self.quitting) return;
        if ([command isEqual:@"alerts"]) {
            [self openSettingsWithCommand:command];
            return;
        }
        [self showPanel];
        if (!self.panelVisible) return;
        self.panel.pendingCommand = command;
        [self deliverCommand:self.panel];
    });
}

- (void)closeTurnAndPanel {
    [self.turnWindow performClose:nil];
    [self.popover performClose:nil];
}

- (void)setMenuText:(NSString *)text {
    if ([self.menuContent.text isEqualToString:text]) return;
    self.menuContent.text = text;
    self.menuContent.needsDisplay = YES;
    CGFloat width = [text sizeWithAttributes:@{NSFontAttributeName: self.menuContent.font}].width;
    self.item.length = self.menuContent.icon.size.width + 10 + (text.length ? 5 + ceil(width) : 0);
}

- (void)applicationDidResignActive:(NSNotification *)notification {
    if (self.turnWindow) [self closeTurnAndPanel];
}

- (void)togglePanel:(id)sender {
    NSEvent *event = NSApp.currentEvent;
    if (event.type == NSEventTypeRightMouseUp ||
        (event.type == NSEventTypeLeftMouseDown && (event.modifierFlags & NSEventModifierFlagControl))) {
        NSPoint clickLocation = NSEvent.mouseLocation;
        [self closeTurnAndPanel];
        NSStatusBarButton *button = self.item.button;
        [button highlight:YES];
        [self.statusMenu popUpMenuPositioningItem:nil atLocation:clickLocation inView:nil];
        [button highlight:self.popover.shown];
        return;
    }
    // AppKit may dismiss a transient popover on the same mouse event before
    // the status button receives its action. That click should only close it.
    if (event.type == NSEventTypeLeftMouseDown && self.dismissedByStatusClick == event.timestamp) return;
    if (self.popover.shown) [self closeTurnAndPanel];
    else [self showPanel];
}

- (void)preparePanel {
    if (self.panel) return;
    self.panel = [[MeterSurface alloc] initWithOwner:self isPanel:YES];
    self.popover = [NSPopover new];
    self.popover.behavior = NSPopoverBehaviorTransient;
    self.popover.animates = NO;
    self.popover.delegate = self;
    self.popover.contentViewController = self.panel;
    self.popover.contentSize = NSMakeSize(PanelWidth, [self panelHeight:DefaultPanelHeight]);
    [self.panel showMessage:self.connectionMessage ?: @"正在连接本地采集服务…"];
}

- (void)sendPanelVisibility:(BOOL)visible {
    WKWebView *web = self.panel.web;
    if (!web || web.hidden || ![self isSurfaceURL:web.URL web:web]) return;
    if (visible) self.panelWasPresented = YES;
    [web callAsyncJavaScript:@"await window.setPanelVisible?.(visible)"
                   arguments:@{@"visible": @(visible)} inFrame:nil inContentWorld:WKContentWorld.pageWorld
           completionHandler:nil];
}

- (void)showPanel {
    if (self.popover.shown || !self.item.button.window) return;
    [self preparePanel];
    if (self.panel.web.hidden && !self.panel.navigation) [self loadSurface:self.panel];
    NSStatusBarButton *button = self.item.button;
    [NSApp activateIgnoringOtherApps:YES];
    [self.popover showRelativeToRect:button.bounds ofView:button preferredEdge:NSRectEdgeMinY];
    if (!self.popover.shown) return;
    self.presentationRevision++;
    self.panelVisible = YES;
    [self sendNativeStateTo:self.panel.web error:nil];
    [self sendPanelVisibility:YES];
    [button highlight:YES];
    [self.panel.view.window makeKeyWindow];
    __weak Monitor *owner = self;
    NSEventMask mask = NSEventMaskKeyDown | NSEventMaskLeftMouseDown | NSEventMaskRightMouseDown | NSEventMaskOtherMouseDown;
    self.panelEventMonitor = [NSEvent addLocalMonitorForEventsMatchingMask:mask handler:^NSEvent *(NSEvent *event) {
        Monitor *app = owner;
        if (event.type != NSEventTypeKeyDown) {
            NSWindow *target = event.window;
            if (!app.turnWindow || target == app.turnWindow || target.parentWindow == app.turnWindow ||
                target == app.item.button.window) return event;
            if (target == app.panel.view.window) {
                // The first click back must not activate a row or control under it.
                [app.turnWindow performClose:nil];
                return nil;
            }
            [app closeTurnAndPanel];
            return event;
        }
        if (event.keyCode == 53 && app.turnWindow &&
            (event.window == app.turnWindow || NSApp.keyWindow == app.turnWindow)) {
            if (!event.isARepeat) [app.turnWindow performClose:nil];
            return nil;
        }
        if (event.keyCode == 53 && app.popover.shown &&
            (event.window == app.panel.view.window || NSApp.keyWindow == app.panel.view.window)) {
            if (!event.isARepeat) [app dismissPickerOrPanel];
            return nil;
        }
        return event;
    }];
}

- (void)dismissPickerOrPanel {
    NSPopover *panel = self.popover;
    NSUInteger revision = self.presentationRevision;
    WKWebView *web = self.panel.web;
    if (!web || web.hidden) {
        [self closeActive:nil];
        return;
    }
    [web evaluateJavaScript:@"Boolean(window.callMonitor?.dismissPicker?.())" completionHandler:^(id handled, NSError *error) {
        if (revision == self.presentationRevision && self.panelVisible && (error || ![handled boolValue])) {
            if (self.turnWindow) [self.turnWindow performClose:nil];
            else [panel performClose:nil];
        }
    }];
}

- (BOOL)popoverShouldClose:(NSPopover *)popover {
    return popover != self.popover || !self.turnWindow;
}

- (void)popoverWillClose:(NSNotification *)notification {
    if (notification.object != self.popover) return;
    self.panelVisible = NO;
    self.panel.pendingCommand = nil;
    [self sendPanelVisibility:NO];
    NSStatusBarButton *button = self.item.button;
    NSEvent *event = NSApp.currentEvent;
    NSRect screenRect = [button.window convertRectToScreen:[button convertRect:button.bounds toView:nil]];
    if (event.type == NSEventTypeLeftMouseDown && NSPointInRect(NSEvent.mouseLocation, screenRect)) {
        self.dismissedByStatusClick = event.timestamp;
    }
}

- (void)popoverDidClose:(NSNotification *)notification {
    if (notification.object != self.popover) return;
    if (self.panelEventMonitor) [NSEvent removeMonitor:self.panelEventMonitor];
    self.panelEventMonitor = nil;
    [self.item.button highlight:NO];
}

- (void)openSettings:(id)sender {
    [self openSettingsWithCommand:nil];
}

- (void)openSettingsWithCommand:(NSString *)command {
    [self closeTurnAndPanel];
    self.skillError = nil;
    self.styleError = nil;
    if (!self.settingsWindow) {
        self.settings = [[MeterSurface alloc] initWithOwner:self isPanel:NO];
        NSRect visible = (self.item.button.window.screen ?: NSScreen.mainScreen).visibleFrame;
        NSRect content = NSMakeRect(0, 0, MIN(680, visible.size.width), MIN(540, visible.size.height - 32));
        self.settingsWindow = [[NSWindow alloc] initWithContentRect:content
            styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable
            backing:NSBackingStoreBuffered defer:NO];
        self.settingsWindow.title = @"Antidex 设置";
        self.settingsWindow.minSize = NSMakeSize(430, 360);
        self.settingsWindow.releasedWhenClosed = NO;
        self.settingsWindow.delegate = self;
        self.settingsWindow.contentViewController = self.settings;
        [self.settingsWindow center];
        [self.settingsWindow setFrameAutosaveName:@"AntidexPreferences"];
    }
    self.settings.pendingCommand = command;
    if (self.settings.web.hidden && !self.settings.navigation) [self loadSurface:self.settings];
    [self.settingsWindow deminiaturize:nil];
    [self.settingsWindow makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
    [self deliverCommand:self.settings];
}

- (NSWindow *)makeTurnWindow {
    NSWindow *anchor = self.panel.view.window;
    NSScreen *screen = anchor.screen ?: NSScreen.mainScreen;
    NSRect area = NSInsetRect(screen.visibleFrame, 10, 10);
    // Center the entire frame on the display, including the title bar. Keep
    // equal margins even when the Dock takes space on only one side.
    CGFloat x = NSMidX(screen.frame), y = NSMidY(screen.frame);
    CGFloat width = MIN(850, 2 * MIN(x - NSMinX(area), NSMaxX(area) - x));
    NSWindowStyleMask style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                              NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable;
    CGFloat titleHeight = NSHeight([NSWindow frameRectForContentRect:NSZeroRect styleMask:style]);
    CGFloat height = MIN(670, 2 * MIN(y - NSMinY(area), NSMaxY(area) - y) - titleHeight);
    NSRect content = NSMakeRect(0, 0, width, height);
    NSWindow *window = [[NSWindow alloc] initWithContentRect:content styleMask:style backing:NSBackingStoreBuffered defer:NO];
    window.title = @"对话详情";
    window.contentMinSize = NSMakeSize(MIN(510, width), MIN(400, height));
    window.releasedWhenClosed = NO;
    window.delegate = self;
    window.contentViewController = self.turn;
    [window setContentSize:content.size];
    // Keep zoom in the same Space as the menu. This is a peer window, so it
    // can move and resize independently of the status item's popover.
    window.collectionBehavior = NSWindowCollectionBehaviorFullScreenNone;
    window.level = anchor.level;
    [window setFrameOrigin:NSMakePoint(round(x - NSWidth(window.frame) / 2),
                                       round(y - NSHeight(window.frame) / 2))];
    return window;
}

- (void)presentTurnWindow {
    [NSApp activateIgnoringOtherApps:YES];
    [self.turnWindow deminiaturize:nil];
    [self.turnWindow makeKeyAndOrderFront:nil];
}

- (void)openTurn:(NSDictionary *)body {
    NSString *provider = body[@"provider"], *ident = body[@"id"];
    if (![provider isEqual:@"codex"] && ![provider isEqual:@"antigravity"]) return;
    if (![ident isKindOfClass:NSString.class] || !ident.length || ident.length > 2048) return;
    NSMutableDictionary *selection = [@{@"provider": provider, @"id": ident} mutableCopy];
    NSNumber *matched = body[@"matched"];
    if ([matched isKindOfClass:NSNumber.class] && CFGetTypeID((__bridge CFTypeRef)matched) != CFBooleanGetTypeID() &&
        matched.integerValue > 0 && matched.doubleValue == matched.integerValue) selection[@"matched"] = matched;
    self.selectedTurn = selection;
    if (!self.turnWindow) {
        self.popover.behavior = NSPopoverBehaviorApplicationDefined;
        self.turn = [[MeterSurface alloc] initWithOwner:self isPanel:NO];
        [self.turn.web.configuration.userContentController addScriptMessageHandlerWithReply:[MarkdownRenderer new]
            contentWorld:WKContentWorld.pageWorld name:@"markdown"];
        self.turnWindow = [self makeTurnWindow];
    }
    if (!self.turn.navigation) {
        if (self.turn.web.hidden) [self loadSurface:self.turn];
        else [self sendNativeStateTo:self.turn.web error:nil];
    }
    [self presentTurnWindow];
}

- (void)closeActive:(id)sender {
    if (self.setup.window.isKeyWindow) [self.setup.window performClose:nil];
    else if (self.settingsWindow.isKeyWindow) [self.settingsWindow performClose:nil];
    else if (self.turnWindow) [self.turnWindow performClose:nil];
    else if (self.popover.shown) [self.popover performClose:nil];
    else [self.settingsWindow performClose:nil];
}

- (void)windowWillClose:(NSNotification *)notification {
    if (notification.object == self.turnWindow) {
        [self.turn detach];
        self.turnWindow.contentViewController = nil;
        self.turn = nil;
        self.turnWindow = nil;
        self.selectedTurn = nil;
        self.popover.behavior = NSPopoverBehaviorTransient;
        dispatch_async(dispatch_get_main_queue(), ^{
            if (!self.turnWindow && self.panelVisible && NSApp.active) [self.panel.view.window makeKeyWindow];
        });
    } else if (notification.object == self.settingsWindow) {
        [self.settings detach];
        self.settingsWindow.contentViewController = nil;
        self.settings = nil;
        self.settingsWindow = nil;
    }
}

- (void)windowDidBecomeKey:(NSNotification *)notification {
    if (notification.object == self.settingsWindow) [self sendNativeStateTo:self.settings.web error:nil];
}

- (void)windowDidResignKey:(NSNotification *)notification {
    NSWindow *window = self.turnWindow;
    if (notification.object != window) return;
    // An accessory app can lose its key window without deactivating. Wait
    // for AppKit to finish handing focus to the next window before closing.
    dispatch_async(dispatch_get_main_queue(), ^{
        if (window != self.turnWindow || window.keyWindow || window.miniaturized) return;
        NSWindow *next = NSApp.keyWindow;
        if (next == self.panel.view.window) [window performClose:nil];
        else if (next.parentWindow != window) [self closeTurnAndPanel];
    });
}

- (void)loadSurface:(MeterSurface *)surface {
    if (!surface) return;
    if (!self.address) {
        [surface showMessage:self.connectionMessage ?: @"正在连接本地采集服务…"];
        [self connect];
        return;
    }
    NSURL *target = self.address;
    if (surface == self.settings) target = [target URLByAppendingPathComponent:@"settings"];
    if (surface == self.turn) target = [target URLByAppendingPathComponent:@"turn"];
    [surface showMessage:@"正在载入本机页面…"];
    if (surface == self.panel) self.panelWasPresented = NO;
    surface.navigation = [surface.web loadRequest:[NSURLRequest requestWithURL:target]];
}
// The descriptor can outlive the process. Verify the service and PID before using it.
- (void)findService:(void (^)(NSURL *))done {
    NSString *home = [self dataDirectory];
    NSString *file = [home.stringByExpandingTildeInPath stringByAppendingPathComponent:@"runtime.json"];
    NSData *data = [NSData dataWithContentsOfFile:file];
    id info = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
    NSNumber *port = [info isKindOfClass:NSDictionary.class] ? info[@"port"] : nil;
    NSNumber *processID = [info isKindOfClass:NSDictionary.class] ? info[@"pid"] : nil;
    NSNumber *ownerID = [info isKindOfClass:NSDictionary.class] ? info[@"owner_pid"] : nil;
    // A previous menu's service can still answer while its owner is already gone.
    if (![port isKindOfClass:NSNumber.class] || port.integerValue < 1 || port.integerValue > 65535 ||
        (ownerID && (![ownerID isKindOfClass:NSNumber.class] || ownerID.intValue <= 0 || kill(ownerID.intValue, 0))) ||
        ![processID isKindOfClass:NSNumber.class] || processID.intValue <= 0 || kill(processID.intValue, 0)) {
        done(nil);
        return;
    }
    NSURL *base = [NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%ld/", (long)port.integerValue]];
    NSURLRequest *query = [NSURLRequest requestWithURL:[base URLByAppendingPathComponent:@"api/health"]
                                          cachePolicy:NSURLRequestReloadIgnoringLocalCacheData timeoutInterval:1.5];
    [[self.client dataTaskWithRequest:query completionHandler:^(NSData *body, NSURLResponse *response, NSError *error) {
        id fields = body ? [NSJSONSerialization JSONObjectWithData:body options:0 error:nil] : nil;
        BOOL valid = !error && [response isKindOfClass:NSHTTPURLResponse.class] && ((NSHTTPURLResponse *)response).statusCode == 200
                     && [fields isKindOfClass:NSDictionary.class] && [fields[@"app"] isEqual:@"Antidex"]
                     && [fields[@"pid"] isEqual:processID];
        dispatch_async(dispatch_get_main_queue(), ^{ done(valid ? base : nil); });
    }] resume];
}

- (void)connect {
    if (self.connecting || self.quitting) return;
    if (!self.setup.pythonPath && !self.child.running) {
        if (!self.setup.busy) [self.setup refresh];
        return;
    }
    self.connecting = YES;
    [self.retry invalidate];
    [self findService:^(NSURL *found) {
        if (self.quitting) return;
        if (found) { [self ready:found]; return; }
        [self setConnectionMessage:@"正在连接本地采集服务…"];
        self.address = nil;
        if (!self.child.running) {
            NSString *error = [self startChild];
            if (error) { [self failed:error]; return; }
        }
        [self awaitService:80];
    }];
}

- (NSString *)startChild {
    NSString *python = self.setup.pythonPath;
    NSURL *root = NSBundle.mainBundle.resourceURL;
    NSString *script = [root URLByAppendingPathComponent:@"antidex.py"].path;
    if (!python || ![NSFileManager.defaultManager fileExistsAtPath:script]) return @"请检查 Python 3 和应用资源";
    NSTask *task = [[NSTask alloc] init];
    task.executableURL = [NSURL fileURLWithPath:python];
    task.arguments = @[@"-B", script, @"serve", @"--port", @"0"];
    task.currentDirectoryURL = root;
    NSMutableDictionary *env = RuntimeSetup.serviceEnvironment;
    env[@"ANTIDEX_PARENT_PID"] = @(NSProcessInfo.processInfo.processIdentifier).stringValue;
    self.resetKey = NSUUID.UUID.UUIDString;
    env[@"ANTIDEX_RESET_KEY"] = self.resetKey;
    self.detailKey = NSUUID.UUID.UUIDString;
    env[@"ANTIDEX_DETAIL_KEY"] = self.detailKey;
    task.environment = env;
    task.standardInput = NSFileHandle.fileHandleWithNullDevice;
    task.standardOutput = NSFileHandle.fileHandleWithNullDevice;
    task.standardError = NSFileHandle.fileHandleWithNullDevice;
    __weak Monitor *owner = self;
    task.terminationHandler = ^(NSTask *finished) {
        dispatch_async(dispatch_get_main_queue(), ^{
            Monitor *app = owner;
            if (!app || app.child != finished || app.quitting) return;
            app.child = nil;
            if (!app.connecting) [app connect];
        });
    };
    NSError *error = nil;
    if (![task launchAndReturnError:&error]) return error.localizedDescription ?: @"无法启动采集服务";
    self.child = task;
    return nil;
}

- (void)awaitService:(NSUInteger)attempts {
    if (self.quitting) return;
    [self findService:^(NSURL *found) {
        if (self.quitting) return;
        if (found) { [self ready:found]; return; }
        if (attempts <= 1) { [self failed:@"服务启动超时，请检查本机 Python 3"]; return; }
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC / 4), dispatch_get_main_queue(),
                       ^{ [self awaitService:attempts - 1]; });
    }];
}

- (void)ready:(NSURL *)base {
    BOOL changed = ![self.address isEqual:base];
    self.address = base;
    self.connecting = NO;
    self.retryDelay = 3;
    [self preparePanel];
    if (changed || (self.panel.web.hidden && !self.panel.navigation)) [self loadSurface:self.panel];
    if (changed || (self.settings.web.hidden && !self.settings.navigation)) [self loadSurface:self.settings];
    if (changed || (self.turn.web.hidden && !self.turn.navigation)) [self loadSurface:self.turn];
    [self refreshStatus];
}

- (void)failed:(NSString *)detail {
    self.connecting = NO;
    self.connectionMessage = detail;
    [self.retry invalidate];
    self.retry = [NSTimer scheduledTimerWithTimeInterval:self.retryDelay repeats:NO block:^(NSTimer * __unused timer) {
        [self connect];
    }];
    self.retryDelay = MIN(60, self.retryDelay * 2);
}

- (void)refreshStatus {
    NSURL *base = self.address;
    if (self.quitting || !base) return;
    [self.statusTimer invalidate];
    [self.statusRequest cancel];
    NSURLRequest *query = [NSURLRequest requestWithURL:[base URLByAppendingPathComponent:@"api/status"]
                                          cachePolicy:NSURLRequestReloadIgnoringLocalCacheData timeoutInterval:3];
    NSUInteger revision = ++self.statusRevision;
    self.statusRequest = [self.client dataTaskWithRequest:query completionHandler:^(NSData *body, NSURLResponse *response, NSError *error) {
        id result = body ? [NSJSONSerialization JSONObjectWithData:body options:0 error:nil] : nil;
        BOOL success = !error && [response isKindOfClass:NSHTTPURLResponse.class] &&
                       ((NSHTTPURLResponse *)response).statusCode == 200 && [result isKindOfClass:NSDictionary.class];
        dispatch_async(dispatch_get_main_queue(), ^{
            if (self.quitting || revision != self.statusRevision || ![base isEqual:self.address]) return;
            self.statusRequest = nil;
            NSTimeInterval delay = 15;
            NSString *hint = success && [result[@"quota_hint"] isKindOfClass:NSString.class] ?
                             result[@"quota_hint"] : @"Antidex 用量监测";
            self.item.button.toolTip = hint;
            [self.item.button setAccessibilityLabel:hint];
            if (success) {
                [self.quotaAlerts observeStatus:result];
                NSString *text = [result[@"text"] isKindOfClass:NSString.class] && ![result[@"menu_display"] isEqual:@"icon"] ? result[@"text"] : @"";
                [self setMenuText:text];
                NSString *theme = result[@"theme"];
                NSAppearanceName name = [theme isEqual:@"dark"] ? NSAppearanceNameDarkAqua :
                                        [theme isEqual:@"light"] ? NSAppearanceNameAqua : nil;
                NSApp.appearance = name ? [NSAppearance appearanceNamed:name] : nil;
                id seconds = result[@"refresh_seconds"];
                if ([seconds isKindOfClass:NSNumber.class]) delay = MAX(5, MIN(300, [seconds doubleValue]));
            }
            if (!success) {
                self.connectionMessage = @"暂时无法读取采集服务，正在重新连接…";
                [self setMenuText:@""];
                delay = 3;
            }
            self.statusTimer = [NSTimer scheduledTimerWithTimeInterval:delay repeats:NO block:^(NSTimer * __unused timer) {
                if (success) [self refreshStatus];
                else [self connect];
            }];
        });
    }];
    [self.statusRequest resume];
}

- (BOOL)isLocalURL:(NSURL *)url {
    return [url.scheme isEqual:self.address.scheme] && [url.host isEqual:self.address.host] &&
           [url.port isEqual:self.address.port] && !url.user && !url.password;
}

- (BOOL)isSurfaceURL:(NSURL *)url web:(WKWebView *)web {
    if (![self isLocalURL:url]) return NO;
    if (web == self.panel.web) return [url.path isEqual:@"/"];
    if (web == self.turn.web) return [url.path isEqual:@"/turn"];
    return web == self.settings.web && [url.path isEqual:@"/settings"];
}

- (void)webView:(WKWebView *)web decidePolicyForNavigationAction:(WKNavigationAction *)action
       decisionHandler:(void (^)(WKNavigationActionPolicy))decision {
    NSURL *target = action.request.URL;
    if (action.targetFrame.isMainFrame && [self isSurfaceURL:target web:web]) {
        decision(WKNavigationActionPolicyAllow);
        return;
    }
    if (action.navigationType == WKNavigationTypeLinkActivated && action.sourceFrame.mainFrame) {
        if ([target.scheme isEqual:@"https"] && [self isSurfaceURL:action.sourceFrame.request.URL web:web]) {
            [NSWorkspace.sharedWorkspace openURL:target];
        } else if (web == self.panel.web && [self isLocalURL:target] && [target.path isEqual:@"/settings"]) {
            [self openSettings:nil];
        }
    }
    decision(WKNavigationActionPolicyCancel);
}

- (void)webView:(WKWebView *)web decidePolicyForNavigationResponse:(WKNavigationResponse *)navigationResponse
       decisionHandler:(void (^)(WKNavigationResponsePolicy))decision {
    NSHTTPURLResponse *response = (NSHTTPURLResponse *)navigationResponse.response;
    if (navigationResponse.isForMainFrame && [self isSurfaceURL:response.URL web:web] &&
        [response isKindOfClass:NSHTTPURLResponse.class] && response.statusCode >= 400) {
        MeterSurface *surface = [self surfaceForWeb:web];
        surface.navigation = nil;
        [surface showMessage:[NSString stringWithFormat:@"本机页面返回 HTTP %ld，请重试", (long)response.statusCode]];
        decision(WKNavigationResponsePolicyCancel);
        return;
    }
    decision(WKNavigationResponsePolicyAllow);
}

- (MeterSurface *)surfaceForWeb:(WKWebView *)web {
    if (web == self.panel.web) return self.panel;
    if (web == self.turn.web) return self.turn;
    return web == self.settings.web ? self.settings : nil;
}

- (void)webView:(WKWebView *)web didFinishNavigation:(WKNavigation *)navigation {
    MeterSurface *surface = [self surfaceForWeb:web];
    if (!surface || surface.navigation != navigation || ![self isSurfaceURL:web.URL web:web]) return;
    surface.navigation = nil;
    [surface showMessage:nil];
    if (surface == self.panel) [self sendPanelVisibility:self.panelVisible];
    [self sendNativeStateTo:web error:nil];
    [self deliverCommand:surface];
}

- (void)webView:(WKWebView *)web didFailProvisionalNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    MeterSurface *surface = [self surfaceForWeb:web];
    if (!surface || surface.navigation != navigation) return;
    surface.navigation = nil;
    [surface showMessage:@"暂时无法打开本机页面，请重试"];
}

- (void)webView:(WKWebView *)web didFailNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    [self webView:web didFailProvisionalNavigation:navigation withError:error];
}

- (void)webViewWebContentProcessDidTerminate:(WKWebView *)web {
    [self loadSurface:[self surfaceForWeb:web]];
}

- (void)sendNativeStateTo:(WKWebView *)web error:(NSString *)error {
    if (![self isSurfaceURL:web.URL web:web]) return;
    SMAppServiceStatus code = SMAppService.mainAppService.status;
    NSString *status = @"unavailable";
    switch (code) {
        case SMAppServiceStatusEnabled: status = @"enabled"; break;
        case SMAppServiceStatusNotRegistered: status = @"disabled"; break;
        case SMAppServiceStatusRequiresApproval: status = @"requiresApproval"; break;
        case SMAppServiceStatusNotFound: status = @"notFound"; break;
        default: break;
    }
    NSMutableDictionary *state = [@{@"login_status": status} mutableCopy];
    if (web == self.settings.web || web == self.panel.web) {
        state[@"update"] = self.installer.state;
        state[@"skill"] = @{@"status":self.skill.status, @"message":self.skillError ?: @""};
        NSDictionary *style = self.style.state;
        if (web == self.settings.web) {
            self.stylePath = style[@"path"];
            NSMutableDictionary *details = style.mutableCopy;
            details[@"message"] = self.styleError ?: @"";
            state[@"style"] = details;
        } else {
            state[@"style"] = @{@"status":style[@"status"]};
        }
        state[@"setup_notice"] = self.setup.notice ?: @"";
    }
    // Only the menu panel and its own collector share this per-launch capability.
    if (web == self.panel.web && self.child.running && self.resetKey) state[@"reset_key"] = self.resetKey;
    if (web == self.turn.web && self.selectedTurn) {
        state[@"turn"] = self.selectedTurn;
        if (self.child.running && self.detailKey) state[@"detail_key"] = self.detailKey;
    }
    if (error.length) state[@"error"] = error;
    [web callAsyncJavaScript:@"window.dispatchEvent(new CustomEvent('antidex-native', {detail: state}));"
                   arguments:@{@"state": state} inFrame:nil inContentWorld:WKContentWorld.pageWorld completionHandler:nil];
}

- (BOOL)handleInstallationAction:(NSString *)action {
    if ([action isEqual:@"installSkill"]) self.skillError = [self.skill install];
    else if ([action isEqual:@"installStyle"]) self.styleError = [self.style installAtPath:self.stylePath];
    else if ([action isEqual:@"uninstallSkill"] || [action isEqual:@"uninstallStyle"]) {
        [self confirmRemovalOfStyle:[action isEqual:@"uninstallStyle"]];
        return YES;
    } else if ([action isEqual:@"revealSkill"]) {
        [NSWorkspace.sharedWorkspace activateFileViewerSelectingURLs:@[self.skill.fileURL]];
        return YES;
    } else if ([action isEqual:@"revealStyle"] && self.stylePath.length) {
        [NSWorkspace.sharedWorkspace activateFileViewerSelectingURLs:@[[NSURL fileURLWithPath:self.stylePath]]];
        return YES;
    } else return NO;
    [self refreshNativeState];
    return YES;
}

- (void)confirmRemovalOfStyle:(BOOL)style {
    NSString *path = self.stylePath;
    NSAlert *alert = [NSAlert new];
    alert.messageText = style ? @"卸载沟通与方案讨论风格？" : @"卸载 CUskill？";
    alert.informativeText = style ? [NSString stringWithFormat:@"仅移除 %@ 中由 Antidex 管理的沟通风格指令，保留其他内容。", path] :
        @"将移除 Antigravity 的全局 Skill /codex-use。Codex CLI、会话和其他 Skill 会保留。";
    [alert addButtonWithTitle:@"取消"];
    [alert addButtonWithTitle:@"卸载"].hasDestructiveAction = YES;
    [alert beginSheetModalForWindow:self.settingsWindow completionHandler:^(NSModalResponse response) {
        if (response != NSAlertSecondButtonReturn) return;
        if (style) self.styleError = [self.style uninstallAtPath:path];
        else self.skillError = [self.skill uninstall];
        [self refreshNativeState];
    }];
}

- (void)updateLogin:(BOOL)enabled web:(WKWebView *)web {
    SMAppService *service = SMAppService.mainAppService;
    NSError *error = nil;
    if (enabled && service.status != SMAppServiceStatusEnabled && service.status != SMAppServiceStatusRequiresApproval) {
        [service registerAndReturnError:&error];
    } else if (!enabled && (service.status == SMAppServiceStatusEnabled || service.status == SMAppServiceStatusRequiresApproval)) {
        [service unregisterAndReturnError:&error];
    }
    [self sendNativeStateTo:web error:error.localizedDescription];
}

- (void)finishExport:(NSString *)state {
    self.exporting = NO;
    WKWebView *web = self.panel.web;
    if ([self isSurfaceURL:web.URL web:web]) {
        [web callAsyncJavaScript:@"window.dispatchEvent(new CustomEvent('antidex-export', {detail: state}));"
                       arguments:@{@"state": state} inFrame:nil inContentWorld:WKContentWorld.pageWorld
               completionHandler:nil];
    }
    if ([state isEqual:@"failed"] && !self.quitting) {
        NSAlert *alert = [NSAlert new];
        alert.messageText = @"未能保存 CSV";
        alert.informativeText = @"请检查目标文件夹和本机采集服务，再重新导出。";
        [alert runModal];
    }
}

- (void)exportCSV:(NSDictionary *)params {
    if (self.exporting || !self.address) return;
    self.exporting = YES;
    NSURL *base = self.address;
    NSData *data = [NSJSONSerialization dataWithJSONObject:params options:0 error:nil];
    if (!data || data.length > 32768) {
        [self finishExport:@"failed"];
        return;
    }
    // Only the native save dialog can choose a path. The WebView supplies filters.
    NSSavePanel *panel = [NSSavePanel savePanel];
    if (self.turnWindow) panel.level = self.turnWindow.level;
    panel.allowedContentTypes = @[UTTypeCommaSeparatedText];
    panel.canCreateDirectories = YES;
    BOOL sessions = [params[@"view"] isEqual:@"sessions"];
    panel.title = sessions ? @"导出会话汇总" : @"导出调用记录";
    panel.message = sessions ? @"导出全部匹配的会话，包含会话名称和 ID。" :
                               @"导出全部匹配的调用，包含用量和会话 ID。";
    NSDateFormatter *formatter = [NSDateFormatter new];
    formatter.locale = [NSLocale localeWithLocaleIdentifier:@"en_US_POSIX"];
    formatter.dateFormat = @"yyyy-MM-dd-HHmmss";
    panel.nameFieldStringValue = [NSString stringWithFormat:@"Antidex-%@-%@.csv",
                                  sessions ? @"会话" : @"调用", [formatter stringFromDate:NSDate.date]];
    [panel beginWithCompletionHandler:^(NSModalResponse response) {
        if (response != NSModalResponseOK) { [self finishExport:@"cancelled"]; return; }
        NSURL *destination = panel.URL;
        if (!destination.isFileURL || ![base isEqual:self.address]) { [self finishExport:@"failed"]; return; }
        NSMutableURLRequest *request = [NSMutableURLRequest requestWithURL:[base URLByAppendingPathComponent:@"api/export"]
                                               cachePolicy:NSURLRequestReloadIgnoringLocalCacheData timeoutInterval:120];
        request.HTTPMethod = @"POST";
        request.HTTPBody = data;
        [request setValue:@"application/json" forHTTPHeaderField:@"Content-Type"];
        [request setValue:@"1" forHTTPHeaderField:@"X-Antidex-Request"];
        [[self.client downloadTaskWithRequest:request completionHandler:^(NSURL *file, NSURLResponse *result, NSError *error) {
            BOOL ok = !error && file && [result isKindOfClass:NSHTTPURLResponse.class] &&
                      ((NSHTTPURLResponse *)result).statusCode == 200 && [result.MIMEType isEqual:@"text/csv"];
            if (ok) {
                NSData *csv = [NSData dataWithContentsOfURL:file options:NSDataReadingMappedIfSafe error:nil];
                ok = csv.length && [csv writeToURL:destination options:NSDataWritingAtomic error:nil];
            }
            dispatch_async(dispatch_get_main_queue(), ^{ [self finishExport:ok ? @"saved" : @"failed"]; });
        }] resume];
    }];
}

- (void)userContentController:(WKUserContentController *)controller didReceiveScriptMessage:(WKScriptMessage *)message {
    WKWebView *web = message.webView;
    WKSecurityOrigin *origin = message.frameInfo.securityOrigin;
    if (!web || !message.frameInfo.isMainFrame || ![message.name isEqual:@"antidex"] ||
        ![origin.protocol isEqual:self.address.scheme] || ![origin.host isEqual:self.address.host] ||
        origin.port != self.address.port.integerValue || ![self isSurfaceURL:message.frameInfo.request.URL web:web] ||
        ![message.body isKindOfClass:NSDictionary.class]) return;
    NSDictionary *body = message.body;
    NSString *action = body[@"action"];
    if (web == self.turn.web) {
        if ([action isEqual:@"close"]) [self.turnWindow performClose:nil];
        else if ([action isEqual:@"nativeState"]) [self sendNativeStateTo:web error:nil];
        return;
    }
    if (web == self.settings.web && self.settingsWindow.visible && !self.settingsWindow.attachedSheet &&
        [self handleInstallationAction:action]) return;
    if ([action isEqual:@"openTurn"] && web == self.panel.web && self.panelVisible) [self openTurn:body];
    else if ([action isEqual:@"settings"]) [self openSettings:nil];
    else if ([action isEqual:@"showSkill"] && web == self.panel.web && self.panelVisible) [self openSettingsWithCommand:@"skill"];
    else if ([action isEqual:@"showStyle"] && web == self.panel.web && self.panelVisible) [self openSettingsWithCommand:@"style"];
    else if ([action isEqual:@"exportCSV"] && web == self.panel.web && self.panelVisible &&
             [body[@"params"] isKindOfClass:NSDictionary.class]) [self exportCSV:body[@"params"]];
    else if ([action isEqual:@"close"]) {
        if (web == self.panel.web && self.turnWindow) [self.turnWindow performClose:nil];
        else if (web == self.panel.web) [self.popover performClose:nil];
        else [self.settingsWindow performClose:nil];
    } else if ([action isEqual:@"quit"]) [NSApp terminate:nil];
    else if ([action isEqual:@"resize"] && web == self.panel.web && [body[@"height"] isKindOfClass:NSNumber.class]) {
        double height = [body[@"height"] doubleValue];
        if (isfinite(height) && (self.panelVisible || !self.panelWasPresented)) {
            self.popover.contentSize = NSMakeSize(PanelWidth, [self panelHeight:height]);
        }
    } else if ([action isEqual:@"nativeState"]) [self sendNativeStateTo:web error:nil];
    else if ([action isEqual:@"showSetup"] && (web == self.settings.web || (web == self.panel.web && self.panelVisible))) [self showSetup:nil];
    else if ([action isEqual:@"checkUpdates"] && web == self.settings.web) [self.updates check];
    else if ([action isEqual:@"autoInstall"] && web == self.settings.web && [body[@"enabled"] isKindOfClass:NSNumber.class]) {
        self.installer.autoInstall = [body[@"enabled"] boolValue];
    } else if ([action isEqual:@"installUpdate"] && (web == self.settings.web || (web == self.panel.web && self.panelVisible))) [self installUpdate:nil];
    else if ([action isEqual:@"openRelease"] && (web == self.settings.web || web == self.panel.web)) [self openRelease:nil];
    else if ([action isEqual:@"login"] && web == self.settings.web && [body[@"enabled"] isKindOfClass:NSNumber.class]) {
        [self updateLogin:[body[@"enabled"] boolValue] web:web];
    } else if ([action isEqual:@"openLoginSettings"] && web == self.settings.web) {
        [SMAppService openSystemSettingsLoginItems];
    } else if ([action isEqual:@"openData"] && web == self.settings.web) {
        BOOL opened = [NSWorkspace.sharedWorkspace openURL:[NSURL fileURLWithPath:[self dataDirectory] isDirectory:YES]];
        [self sendNativeStateTo:web error:opened ? nil : @"未能打开用量数据目录"];
    } else if ([action isEqual:@"requestAlerts"] && web == self.settings.web) {
        __weak WKWebView *requestingWeb = web;
        [self.quotaAlerts requestPermission:^(BOOL granted, NSString *message) {
            dispatch_async(dispatch_get_main_queue(), ^{
                WKWebView *target = requestingWeb;
                if (!target || target != self.settings.web || ![self isSurfaceURL:target.URL web:target]) return;
                [target callAsyncJavaScript:@"window.dispatchEvent(new CustomEvent('antidex-alert-permission', {detail: result}));"
                                  arguments:@{@"result": @{@"granted": @(granted), @"message": message ?: @""}}
                                    inFrame:nil inContentWorld:WKContentWorld.pageWorld completionHandler:nil];
            });
        }];
    } else if ([action isEqual:@"refreshMenu"]) {
        if (web == self.settings.web && [body[@"settings"] isKindOfClass:NSDictionary.class] &&
            [self isSurfaceURL:self.panel.web.URL web:self.panel.web]) {
            [self.panel.web callAsyncJavaScript:@"await window.panelSettingsChanged?.(settings)"
                                      arguments:@{@"settings": body[@"settings"]} inFrame:nil
                                 inContentWorld:WKContentWorld.pageWorld completionHandler:nil];
        }
        [self refreshStatus];
    }
}

- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender {
    if (self.waitingForQuitSave) return NSTerminateLater;
    if (!self.panelWasPresented || self.panel.web.hidden) return NSTerminateNow;
    self.waitingForQuitSave = YES;
    void (^finish)(void) = ^{
        if (!self.waitingForQuitSave) return;
        self.waitingForQuitSave = NO;
        [sender replyToApplicationShouldTerminate:YES];
    };
    [self.panel.web callAsyncJavaScript:@"await window.flushPanelState?.()"
                              arguments:@{} inFrame:nil inContentWorld:WKContentWorld.pageWorld
                      completionHandler:^(id __unused result, NSError * __unused error) { finish(); }];
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 6 * NSEC_PER_SEC), dispatch_get_main_queue(), finish);
    return NSTerminateLater;
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    self.quitting = YES;
    [self.updates stop];
    [self.retry invalidate];
    [self.statusTimer invalidate];
    [self.statusRequest cancel];
    if (self.panelEventMonitor) [NSEvent removeMonitor:self.panelEventMonitor];
    [self.panel detach];
    [self.settings detach];
    [self.turn detach];
    if (self.child.running) [self.child terminate];
}
@end

int main(void) {
    @autoreleasepool {
        NSApplication *app = NSApplication.sharedApplication;
        __attribute__((objc_precise_lifetime)) Monitor *monitor = [[Monitor alloc] init];
        app.delegate = monitor;
        [app run];
    }
    return 0;
}
