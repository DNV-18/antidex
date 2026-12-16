// Compile with -Imac -fobjc-arc -framework AppKit tests/runtime_setup.m mac/SetupWindow.m.
#import "RuntimeSetup.m"
#include <assert.h>

// Record the choices at the confirmation boundary. Never invoke an installer.
@interface SetupTest : RuntimeSetup
@property (copy) NSArray *offered;
@end

@implementation SetupTest
- (void)confirmInstall:(NSArray *)items { self.offered = [items valueForKey:@"action"]; }
@end

int main(void) {
    @autoreleasepool {
        SetupTest *setup = [SetupTest new];
        setup.rows = setupRows(nil, nil, NO, nil);
        assert(setup.rows.count == 1 && [setup.rows[0][@"action"] isEqual:@"pythonHelp"]);
        [setup handleAction:@"installAll"];
        assert(!setup.offered);
        setup.rows = setupRows(nil, nil, YES, nil);
        [setup handleAction:@"installAll"];
        assert([setup.offered isEqual:@[@"python"]]);
        assert([setupRows(@"/python", nil, YES, nil)[1][@"status"] isEqual:@"检查未完成"]);

        NSMutableDictionary *report = [@{@"python":@"3.9.6", @"zstd":@"missing", @"agy":@"missing",
                                         @"codexLogs":@YES, @"archives":@YES} mutableCopy];
        setup.rows = setupRows(@"/python", report, YES, nil);
        assert(setup.rows.count == 6 && [setup.rows[1][@"level"] isEqual:@"warning"]);
        assert([setup.rows[2][@"level"] isEqual:@"warning"]);
        assert([setup.rows[4][@"level"] isEqual:@"ok"] && [setup.rows[5][@"level"] isEqual:@"neutral"]);
        [setup handleAction:@"installAll"];
        assert(([setup.offered isEqual:@[@"zstd", @"codex", @"agy"]]));
        [setup handleAction:@"zstd"];
        assert([setup.offered isEqual:@[@"zstd"]]);
        setup.offered = nil;
        [setup handleAction:@"python"];
        [setup handleAction:@"install anything"];
        assert(!setup.offered && !brewArguments(@"install anything"));
        assert(([brewArguments(@"agy") isEqual:@[@"install", @"--cask", @"antigravity-cli"]]));
        setup.busy = YES;
        [setup handleAction:@"installAll"];
        assert(!setup.offered);
        setup.busy = NO;

        report[@"archives"] = @NO;
        report[@"agy"] = @"1.5.21";
        setup.rows = setupRows(@"/python", report, NO, nil);
        assert([setup.rows[1][@"level"] isEqual:@"neutral"] && [setup.rows[1][@"action"] isEqual:@"zstdHelp"]);
        assert([setup.rows[2][@"action"] isEqual:@"codexSite"]);
        assert([setup.rows[3][@"action"] isEqual:@"agySite"] && [setup.rows[3][@"status"] containsString:@"需升级"]);
        [setup handleAction:@"installAll"];
        assert(!setup.offered);
        report[@"zstd"] = @"builtin";
        report[@"agy"] = @"1.5.23";
        report[@"agyOK"] = @YES;
        report[@"codexCLI"] = @YES;
        setup.rows = setupRows(@"/python", report, YES, nil);
        for (NSDictionary *item in setup.rows) assert(!item[@"action"]);
        [setup handleAction:@"installAll"];
        assert(!setup.offered);
    }
    return 0;
}
