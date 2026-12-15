#import "MarkdownRenderer.h"

// Foundation enumerates inline runs, each with a path to its containing
// paragraph, list, table, etc. Reuse each block once, in document order.
static NSMutableArray *BlockContents(NSPresentationIntent *intent, NSMutableArray *root,
                                     NSMutableDictionary *blocks, NSUInteger depth) {
    if (!intent) return root;
    if (depth > 20 || blocks.count > 16000) return nil;
    NSNumber *key = @(intent.identity);
    if (blocks[key]) return blocks[key];
    NSPresentationIntent *parent = intent.parentIntent;
    NSMutableArray *container = BlockContents(parent, root, blocks, depth + 1);
    if (!container) return nil;

    NSMutableDictionary *block = [NSMutableDictionary dictionary];
    NSString *tag = @"p";
    switch (intent.intentKind) {
        case NSPresentationIntentKindParagraph: break;
        case NSPresentationIntentKindHeader:
            tag = [NSString stringWithFormat:@"h%ld", (long)intent.headerLevel];
            break;
        case NSPresentationIntentKindOrderedList: tag = @"ol"; break;
        case NSPresentationIntentKindUnorderedList: tag = @"ul"; break;
        case NSPresentationIntentKindListItem:
            tag = @"li";
            if (parent.intentKind == NSPresentationIntentKindOrderedList) block[@"value"] = @(intent.ordinal);
            break;
        case NSPresentationIntentKindCodeBlock:
            tag = @"pre";
            if (intent.languageHint.length) block[@"language"] = intent.languageHint;
            break;
        case NSPresentationIntentKindBlockQuote: tag = @"blockquote"; break;
        case NSPresentationIntentKindThematicBreak: tag = @"hr"; break;
        case NSPresentationIntentKindTable:
            tag = @"table";
            if (intent.columnCount > 128) return nil;
            block[@"columns"] = intent.columnAlignments ?: @[];
            break;
        case NSPresentationIntentKindTableHeaderRow: tag = @"thead"; break;
        case NSPresentationIntentKindTableRow:
            // Empty cells cost no runs, but they still expand into DOM nodes.
            if (intent.row * parent.columnCount > 16000) return nil;
            tag = @"tr";
            break;
        case NSPresentationIntentKindTableCell:
            tag = parent.intentKind == NSPresentationIntentKindTableHeaderRow ? @"th" : @"td";
            block[@"column"] = @(intent.column);
            break;
    }
    NSMutableArray *children = [NSMutableArray array];
    block[@"tag"] = tag;
    block[@"children"] = children;
    [container addObject:block];
    blocks[key] = children;
    return children;
}

static NSArray *MarkdownBlocks(NSString *source) {
    NSAttributedString *parsed = [[NSAttributedString alloc] initWithMarkdownString:source
        options:nil baseURL:nil error:nil];
    NSMutableArray *root = [NSMutableArray array];
    NSMutableDictionary *blocks = [NSMutableDictionary dictionary];
    __block NSUInteger runs = 0;
    __block BOOL overflow = NO;
    [parsed enumerateAttributesInRange:NSMakeRange(0, parsed.length) options:0
        usingBlock:^(NSDictionary *attrs, NSRange range, BOOL *stop) {
        NSPresentationIntent *intent = attrs[NSPresentationIntentAttributeName];
        NSMutableArray *children = BlockContents(intent, root, blocks, 0);
        if (!children || ++runs > 32000) {
            overflow = *stop = YES;
            return;
        }
        NSInlinePresentationIntent style = [attrs[NSInlinePresentationIntentAttributeName] unsignedIntegerValue];
        NSString *text = [parsed.string substringWithRange:range];
        if (style & (NSInlinePresentationIntentSoftBreak | NSInlinePresentationIntentLineBreak)) {
            [children addObject:@{@"tag": @"br"}];
            return;
        }
        // Treat HTML as text, and only return the description of an image.
        if (style & NSInlinePresentationIntentBlockHTML) {
            [children addObject:@{@"tag": @"pre", @"children": @[text]}];
            return;
        }
        NSURL *link = attrs[NSLinkAttributeName];
        if (!style && !link && !attrs[NSImageURLAttributeName]) {
            [children addObject:text];
            return;
        }
        NSMutableDictionary *span = [@{@"text": text} mutableCopy];
        if (style & NSInlinePresentationIntentEmphasized) span[@"em"] = @YES;
        if (style & NSInlinePresentationIntentStronglyEmphasized) span[@"strong"] = @YES;
        if (style & NSInlinePresentationIntentCode) span[@"code"] = @YES;
        if (style & NSInlinePresentationIntentStrikethrough) span[@"del"] = @YES;
        if (attrs[NSImageURLAttributeName]) span[@"image"] = @YES;
        if ([link isKindOfClass:NSURL.class] && [link.scheme.lowercaseString isEqual:@"https"] &&
            link.host.length && !link.user && !link.password)
            span[@"href"] = link.absoluteString;
        [children addObject:span];
    }];
    return overflow ? @[] : root;
}

@implementation MarkdownRenderer {
    dispatch_queue_t _queue;
}
- (instancetype)init {
    self = [super init];
    if (self) _queue = dispatch_queue_create("local.antidex.markdown", DISPATCH_QUEUE_SERIAL);
    return self;
}

- (void)userContentController:(WKUserContentController *)controller didReceiveScriptMessage:(WKScriptMessage *)message
                 replyHandler:(void (^)(id, NSString *))replyHandler {
    NSString *source = message.body;
    // Match the 512 Ki character limit of the transcript API (UTF-16 pairs).
    if (!message.frameInfo.mainFrame || ![source isKindOfClass:NSString.class] || source.length > 1024 * 1024) {
        replyHandler(@[], nil);
        return;
    }
    dispatch_async(_queue, ^{
        @autoreleasepool {
            NSArray *blocks = MarkdownBlocks(source);
            dispatch_async(dispatch_get_main_queue(), ^{ replyHandler(blocks, nil); });
        }
    });
}
@end
