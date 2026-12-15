#import <WebKit/WebKit.h>

// Only the conversation window gets this in-memory Foundation Markdown parser.
@interface MarkdownRenderer : NSObject <WKScriptMessageHandlerWithReply>
@end
