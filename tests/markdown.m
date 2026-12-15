// From the repository root, compile with -Imac -fobjc-arc -framework AppKit
// -framework WebKit tests/markdown.m mac/MarkdownRenderer.m. No live data needed.
#import "MarkdownRenderer.h"

int main(void) {
    @autoreleasepool {
        [NSApplication.sharedApplication setActivationPolicy:NSApplicationActivationPolicyProhibited];
        WKWebViewConfiguration *config = [WKWebViewConfiguration new];
        config.websiteDataStore = WKWebsiteDataStore.nonPersistentDataStore;
        [config.userContentController addScriptMessageHandlerWithReply:[MarkdownRenderer new]
            contentWorld:WKContentWorld.pageWorld name:@"markdown"];
        __attribute__((objc_precise_lifetime)) WKWebView *web =
            [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, 510, 400) configuration:config];
        NSMutableString *script = [NSMutableString string];
        for (NSString *path in @[@"web/format.js", @"web/markdown.js", @"tests/markdown.js"]) {
            NSString *source = [NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:nil];
            if (!source) return 2;
            [script appendFormat:@"%@\n", source];
        }
        [script appendString:@"await exerciseMarkdown(); return true;"];
        [web callAsyncJavaScript:script arguments:@{} inFrame:nil inContentWorld:WKContentWorld.pageWorld
            completionHandler:^(id result, NSError *error) {
                if (error) NSLog(@"%@", error);
                exit(![result isEqual:@YES]);
            }];
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:10]];
        NSLog(@"Markdown test timed out");
        return 1;
    }
}
