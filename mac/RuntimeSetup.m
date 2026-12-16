#import "RuntimeSetup.h"
#import "SetupWindow.h"

static NSString *const SeenKey = @"AntidexSetupReviewed";
static NSString *const PythonSite = @"https://www.python.org/downloads/macos/";

// Keep executable selection and package arguments out of the web view.
static NSArray *brewArguments(NSString *package) {
    return @{@"python": @[@"install", @"python"], @"zstd": @[@"install", @"zstd"],
             @"codex": @[@"install", @"--cask", @"codex"],
             @"agy": @[@"install", @"--cask", @"antigravity-cli"]}[package];
}

static NSString *brewPath(void) {
    for (NSString *path in @[@"/opt/homebrew/bin/brew", @"/usr/local/bin/brew"]) {
        if ([NSFileManager.defaultManager isExecutableFileAtPath:path]) return path;
    }
    return nil;
}

// All probes run on a utility queue. Their standard output is a single small record.
static NSData *runTask(NSString *path, NSArray *args, NSDictionary *env, NSTimeInterval timeout) {
    if (!path || ![NSFileManager.defaultManager isExecutableFileAtPath:path]) return nil;
    NSTask *task = [NSTask new];
    task.executableURL = [NSURL fileURLWithPath:path];
    task.currentDirectoryURL = [NSURL fileURLWithPath:@"/" isDirectory:YES];
    task.arguments = args;
    task.environment = env;
    task.standardInput = NSFileHandle.fileHandleWithNullDevice;
    task.standardError = NSFileHandle.fileHandleWithNullDevice;
    NSPipe *pipe = timeout > 0 ? NSPipe.pipe : nil;
    task.standardOutput = pipe ?: (id)NSFileHandle.fileHandleWithNullDevice;
    dispatch_semaphore_t done = dispatch_semaphore_create(0);
    task.terminationHandler = ^(NSTask * __unused finished) { dispatch_semaphore_signal(done); };
    if (![task launchAndReturnError:nil]) return nil;
    dispatch_time_t deadline = timeout > 0 ? dispatch_time(DISPATCH_TIME_NOW, timeout * NSEC_PER_SEC) : DISPATCH_TIME_FOREVER;
    if (dispatch_semaphore_wait(done, deadline)) {
        [task terminate];
        return nil;
    }
    if (task.terminationStatus != 0) return nil;
    return pipe ? [pipe.fileHandleForReading readDataToEndOfFile] : NSData.data;
}

static NSString *developerPython(NSDictionary *env) {
    // /usr/bin/python3 can be a launcher that prompts for developer tools on a clean Mac.
    NSData *data = runTask(@"/usr/bin/xcode-select", @[@"-p"], env, 2);
    if (data.length) {
        NSString *dir = [[[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding]
                         stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet];
        return [dir stringByAppendingPathComponent:@"usr/bin/python3"];
    }
    return nil;
}

static NSString *findPython(NSDictionary *env, NSString *preferred, NSString *developer) {
    NSMutableOrderedSet *paths = [NSMutableOrderedSet orderedSet];
    if (preferred) [paths addObject:preferred];
    [paths addObjectsFromArray:@[@"/opt/homebrew/bin/python3", @"/usr/local/bin/python3",
                                 @"/Library/Frameworks/Python.framework/Versions/Current/bin/python3"]];
    if (developer) [paths addObject:developer];
    for (NSString *path in paths) {
        NSArray *args = @[@"-I", @"-B", @"-S", @"-c", @"import sys, sqlite3, ssl; sys.exit(sys.version_info < (3, 9))"];
        if (runTask(path, args, env, 4)) return path;
    }
    return nil;
}

static NSMutableDictionary *row(NSString *title, NSString *status, NSString *detail, NSString *level) {
    return [@{@"title":title, @"status":status, @"detail":detail, @"level":level} mutableCopy];
}

static void addAction(NSMutableDictionary *item, NSString *key, BOOL canInstall, NSString *fallback) {
    item[@"action"] = canInstall ? key : fallback;
    item[@"installable"] = @(canInstall);
    item[@"button"] = canInstall ? @"安装…" : [fallback hasSuffix:@"Help"] ? @"安装方法" : @"前往官网";
}

static NSDictionary *sourceRow(NSString *name, NSString *bundleID, BOOL logs) {
    BOOL desktop = [NSWorkspace.sharedWorkspace URLForApplicationWithBundleIdentifier:bundleID] != nil;
    NSString *detail = desktop ? @"已检测到桌面版。" : @"未检测到桌面版。";
    detail = [detail stringByAppendingString:logs ? @"可从本机会话日志统计用量。" : @"在这台 Mac 上产生会话日志后会自动采集。"];
    return row(name, logs ? @"已发现会话" : @"未发现会话", detail, logs ? @"ok" : @"neutral");
}

static NSArray *setupRows(NSString *python, NSDictionary *probe, BOOL brew, NSString *developer) {
    NSMutableArray *rows = [NSMutableArray array];
    if (!python) {
        NSMutableDictionary *item = row(@"Python 3.9+", @"未找到可用版本", @"安装后将继续检查 zstd、Codex 和 Antigravity。", @"error");
        addAction(item, @"python", brew, @"pythonHelp");
        return @[item];
    }
    NSString *tools = developer ? @"已检测到 Xcode 命令行工具。" : @"无需另装 Xcode 命令行工具。";
    NSString *pythonInfo = [NSString stringWithFormat:@"本机采集需要 Python 3.9+。%@%@", tools,
                            brew ? @"可用 Homebrew 安装工具。" : @"未检测到 Homebrew。"];
    [rows addObject:row(@"Python", probe[@"python"] ?: @"可用", pythonInfo, @"ok")];
    if (!probe) {
        [rows addObject:row(@"可选工具", @"检查未完成", @"暂时无法读取工具状态，请重新检查。", @"warning")];
        return rows;
    }
    BOOL codex = [probe[@"codexLogs"] boolValue], ag = [probe[@"antigravityLogs"] boolValue];
    BOOL packed = [probe[@"archives"] boolValue];
    NSString *zstd = probe[@"zstd"], *agy = probe[@"agy"];
    BOOL unpack = ![zstd isEqual:@"missing"];
    NSString *zstatus = !unpack ? @"未安装" : [zstd isEqual:@"builtin"] ? @"Python 内置" : @"已安装";
    NSMutableDictionary *archive = row(@"zstd", zstatus,
        unpack ? @"可读取 Codex 压缩历史记录。" : packed ? @"发现 .zst 日志，缺少解压支持会漏计这部分用量。" :
        @"仅在读取 Codex 压缩历史记录时需要。", unpack ? @"ok" : packed ? @"warning" : @"neutral");
    if (!unpack) addAction(archive, @"zstd", brew, @"zstdHelp");
    [rows addObject:archive];

    BOOL cli = [probe[@"codexCLI"] boolValue];
    NSMutableDictionary *codexCLI = row(@"Codex CLI", cli ? @"已安装" : @"未检测到",
        @"登录后可在本地日志未更新时查询额度，并查看和使用重置卡。", cli ? @"ok" : codex ? @"warning" : @"neutral");
    if (!cli) addAction(codexCLI, @"codex", brew, @"codexSite");
    [rows addObject:codexCLI];

    BOOL ready = [probe[@"agyOK"] boolValue], missing = [agy isEqual:@"missing"];
    NSString *version = missing ? @"未安装" : [agy isEqual:@"unknown"] ? @"版本未知" :
                        ready ? agy : [agy stringByAppendingString:@" · 需升级"];
    NSMutableDictionary *agyCLI = row(@"Antigravity CLI", version,
        @"打开并登录 Antigravity 桌面版即可查询额度。可选装并登录 agy 1.5.22 或更高版本作为备用。",
        ready ? @"ok" : @"neutral");
    if (!ready) addAction(agyCLI, @"agy", missing && brew, @"agySite");
    [rows addObject:agyCLI];

    [rows addObject:sourceRow(@"Codex", @"com.openai.codex", codex)];
    [rows addObject:sourceRow(@"Antigravity", @"com.google.antigravity", ag)];
    return rows;
}

@interface RuntimeSetup ()
@property (nonatomic, copy) NSString *pythonPath;
@property (nonatomic, copy) NSString *notice;
@property (nonatomic) BOOL busy;
@property (strong) SetupWindow *panel;
@property (copy) NSArray<NSDictionary *> *rows;
@property (copy) NSString *summary;
@property BOOL firstScan, pendingInstaller;
@end

@implementation RuntimeSetup
+ (NSMutableDictionary *)serviceEnvironment {
    NSMutableDictionary *env = NSProcessInfo.processInfo.environment.mutableCopy;
    env[@"PATH"] = [NSString stringWithFormat:@"/opt/homebrew/bin:/usr/local/bin:%@:%@",
        env[@"PATH"] ?: @"/usr/bin:/bin", [NSHomeDirectory() stringByAppendingPathComponent:@".local/bin"]];
    return env;
}

- (NSWindow *)window { return self.panel.window; }

- (void)present {
    if (!self.panel) {
        self.panel = [SetupWindow new];
        __weak RuntimeSetup *owner = self;
        self.panel.onAction = ^(NSString *action) { [owner handleAction:action]; };
    }
    [self.panel renderRows:self.rows summary:self.summary busy:self.busy];
    [self.panel showWindow:nil];
}

- (void)show {
    if (self.window.attachedSheet) {
        [self.panel showWindow:nil];
        return;
    }
    if (!self.busy) [self refresh];
    [self present];
}

- (void)start {
    self.firstScan = YES;
    [self refresh];
}

- (void)refreshAfterInstaller {
    if (self.pendingInstaller && !self.busy) [self refresh];
}

- (void)refresh { [self scanAfter:nil]; }

- (void)scanAfter:(NSString *)result {
    if (self.busy) return;
    self.pendingInstaller = NO;
    self.busy = YES;
    self.summary = @"正在检查本机工具和会话日志…";
    [self.panel renderRows:self.rows summary:self.summary busy:YES];
    NSDictionary *env = RuntimeSetup.serviceEnvironment;
    NSString *preferred = self.pythonPath;
    NSString *script = [NSBundle.mainBundle pathForResource:@"dependency_check" ofType:@"py"];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSString *developer = developerPython(env);
        NSString *python = findPython(env, preferred, developer);
        if (python && !preferred) {
            dispatch_async(dispatch_get_main_queue(), ^{
                self.pythonPath = python;
                if (self.onChange) self.onChange();
            });
        }
        NSData *data = python && script ? runTask(python, @[@"-B", @"-I", @"-S", script], env, 10) : nil;
        id probe = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:nil] : nil;
        if (![probe isKindOfClass:NSDictionary.class] || ![probe[@"python"] length]) probe = nil;
        NSArray *rows = setupRows(python, probe, brewPath() != nil, developer);
        dispatch_async(dispatch_get_main_queue(), ^{
            self.pythonPath = python;
            self.busy = NO;
            self.rows = rows;
            NSMutableArray *missing = [NSMutableArray array];
            for (NSDictionary *item in rows) {
                if ([item[@"level"] isEqual:@"warning"]) [missing addObject:item[@"title"]];
            }
            self.notice = !python ? @"未找到可用的 Python 3.9+" : !probe ? @"可选工具检查未完成" :
                missing.count ? [@"缺少 " stringByAppendingString:[missing componentsJoinedByString:@"、"]] : @"";
            self.summary = result ?: (!python ? @"需要 Python 才能启动采集服务。已有的用量记录会保留。" :
                !probe ? self.notice : missing.count ? @"部分功能暂不可用。按需安装缺少的工具，其他功能可继续使用。" :
                @"采集服务所需的工具已就绪。可选工具按需安装，此处不检查账号登录状态。");
            [self.panel renderRows:rows summary:self.summary busy:NO];
            BOOL prompt = self.firstScan && (!python || ![NSUserDefaults.standardUserDefaults boolForKey:SeenKey]);
            self.firstScan = NO;
            if (prompt) {
                [NSUserDefaults.standardUserDefaults setBool:YES forKey:SeenKey];
                [self present];
            }
            if (self.onChange) self.onChange();
        });
    });
}

- (void)install:(NSArray<NSDictionary *> *)items {
    NSString *brew = brewPath();
    NSMutableDictionary *env = RuntimeSetup.serviceEnvironment;
    env[@"HOMEBREW_NO_AUTO_UPDATE"] = @"1";
    env[@"HOMEBREW_NO_INSTALL_CLEANUP"] = @"1";
    env[@"HOMEBREW_NO_ANALYTICS"] = @"1";
    env[@"NONINTERACTIVE"] = @"1";
    self.busy = YES;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSMutableArray *failed = [NSMutableArray array];
        for (NSDictionary *item in items) {
            NSArray *args = brewArguments(item[@"action"]);
            dispatch_async(dispatch_get_main_queue(), ^{
                self.summary = [NSString stringWithFormat:@"正在通过 Homebrew 安装 %@…", item[@"title"]];
                [self.panel renderRows:self.rows summary:self.summary busy:YES];
            });
            if (!args || !runTask(brew, args, env, 0)) [failed addObject:item[@"title"]];
        }
        dispatch_async(dispatch_get_main_queue(), ^{
            self.busy = NO;
            NSString *error = failed.count ? [NSString stringWithFormat:@"%@ 安装失败。请检查网络或在终端运行对应的 brew 命令后重新检查。",
                                                [failed componentsJoinedByString:@"、"]] : nil;
            [self scanAfter:error];
        });
    });
}

- (void)confirmInstall:(NSArray<NSDictionary *> *)items {
    NSAlert *alert = [NSAlert new];
    alert.messageText = items.count == 1 ? [NSString stringWithFormat:@"安装 %@？", items.firstObject[@"title"]] : @"选择要安装的工具";
    alert.informativeText = @"将通过 Homebrew 下载并安装所选工具及其依赖。安装完成后会自动重新检查。";
    NSMutableArray<NSButton *> *checks = [NSMutableArray array];
    for (NSDictionary *item in items) {
        NSString *command = [@"brew " stringByAppendingString:[brewArguments(item[@"action"]) componentsJoinedByString:@" "]];
        NSButton *check = [NSButton checkboxWithTitle:command target:nil action:nil];
        check.state = NSControlStateValueOn;
        check.font = [NSFont monospacedSystemFontOfSize:12 weight:NSFontWeightRegular];
        [checks addObject:check];
    }
    if (items.count > 1) {
        NSStackView *choices = [NSStackView stackViewWithViews:checks];
        choices.orientation = NSUserInterfaceLayoutOrientationVertical;
        choices.alignment = NSLayoutAttributeLeading;
        choices.frame = NSMakeRect(0, 0, 320, checks.count * 26);
        alert.accessoryView = choices;
    } else {
        alert.informativeText = [alert.informativeText stringByAppendingFormat:@"\n\n%@", checks.firstObject.title];
    }
    [alert addButtonWithTitle:@"安装"];
    [alert addButtonWithTitle:@"取消"];
    [alert beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse answer) {
        if (answer != NSAlertFirstButtonReturn || self.busy) return;
        NSMutableArray *selected = [NSMutableArray array];
        for (NSUInteger i = 0; i < checks.count; i++) {
            if (checks[i].state == NSControlStateValueOn) [selected addObject:items[i]];
        }
        if (selected.count) [self install:selected];
    }];
}

- (void)openInstaller:(NSString *)site {
    self.pendingInstaller = YES;
    self.summary = @"安装完成后返回这里，点「重新检查」确认结果。";
    [self.panel renderRows:self.rows summary:self.summary busy:NO];
    if (site) {
        [NSWorkspace.sharedWorkspace openURL:[NSURL URLWithString:site]];
    } else {
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            if (runTask(@"/usr/bin/xcode-select", @[@"--install"], RuntimeSetup.serviceEnvironment, 0)) return;
            dispatch_async(dispatch_get_main_queue(), ^{
                if (!self.pendingInstaller) return;
                self.summary = @"无法启动系统安装程序，或命令行工具已安装。请从 Python 官网安装新版 Python 3。";
                [self.panel renderRows:self.rows summary:self.summary busy:NO];
            });
        });
    }
}

- (void)handleAction:(NSString *)action {
    if (self.busy || self.window.attachedSheet) return;
    if ([action isEqual:@"refresh"]) { [self refresh]; return; }
    NSMutableArray *items = [NSMutableArray array];
    BOOL available = NO;
    for (NSDictionary *item in self.rows) {
        BOOL match = [item[@"action"] isEqual:action];
        if (match) available = YES;
        if ((match || [action isEqual:@"installAll"]) && [item[@"installable"] boolValue] &&
            brewArguments(item[@"action"])) [items addObject:item];
    }
    if (items.count) { [self confirmInstall:items]; return; }
    if (!available) return;
    if ([action isEqual:@"codexSite"]) { [self openInstaller:@"https://developers.openai.com/codex/cli/"]; return; }
    if ([action isEqual:@"agySite"]) { [self openInstaller:@"https://antigravity.google/cli"]; return; }
    BOOL python = [action isEqual:@"pythonHelp"];
    if (!python && ![action isEqual:@"zstdHelp"]) return;
    NSAlert *alert = [NSAlert new];
    alert.messageText = python ? @"安装 Python 3.9 或更高版本" : @"安装 zstd";
    alert.informativeText = python ? @"可以通过 macOS 安装 Xcode 命令行工具，其中包含 Python。也可以直接从 Python 官网下载安装包。" :
        @"你的 Python 没有内置 zstd 支持。在 Homebrew 官网按说明安装 Homebrew，然后回到这里点「重新检查」安装 zstd，或在终端运行 brew install zstd。";
    [alert addButtonWithTitle:python ? @"安装命令行工具" : @"Homebrew 官网"];
    if (python) [alert addButtonWithTitle:@"Python 官网"];
    [alert addButtonWithTitle:@"取消"];
    [alert beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse answer) {
        if (answer == NSAlertFirstButtonReturn) [self openInstaller:python ? nil : @"https://brew.sh/"];
        else if (python && answer == NSAlertSecondButtonReturn) [self openInstaller:PythonSite];
    }];
}
@end
