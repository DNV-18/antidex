#import "SetupWindow.h"

static const CGFloat Width = 600, Inset = 22, RowHeight = 66;

static NSTextField *label(NSView *parent, NSString *text, NSRect frame, NSFont *font, NSColor *color) {
    NSTextField *field = [NSTextField wrappingLabelWithString:text];
    field.frame = frame;
    field.font = font;
    field.textColor = color;
    field.maximumNumberOfLines = 2;
    field.toolTip = text;
    [parent addSubview:field];
    return field;
}

@implementation SetupWindow
- (instancetype)init {
    NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, Width, 520)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
        backing:NSBackingStoreBuffered defer:NO];
    window.title = @"Antidex";
    window.releasedWhenClosed = NO;
    [window center];
    return [super initWithWindow:window];
}

- (void)showWindow:(id)sender {
    [super showWindow:sender];
    [NSApp activateIgnoringOtherApps:YES];
}

- (void)choose:(NSButton *)sender {
    if (sender.enabled && self.onAction) self.onAction(sender.identifier);
}

- (void)addButton:(NSString *)title action:(NSString *)action to:(NSView *)parent
            frame:(NSRect)frame busy:(BOOL)busy {
    NSButton *button = [NSButton buttonWithTitle:title target:self action:@selector(choose:)];
    button.frame = frame;
    button.identifier = action;
    button.enabled = !busy;
    [parent addSubview:button];
}

- (void)addRow:(NSDictionary *)row to:(NSView *)list atY:(CGFloat)y busy:(BOOL)busy {
    NSString *level = row[@"level"];
    NSString *symbol = @"minus.circle";
    NSColor *color = NSColor.secondaryLabelColor;
    if ([level isEqual:@"ok"]) {
        symbol = @"checkmark.circle.fill";
        color = NSColor.systemGreenColor;
    } else if ([level isEqual:@"warning"]) {
        symbol = @"exclamationmark.triangle.fill";
        color = NSColor.systemOrangeColor;
    } else if ([level isEqual:@"error"]) {
        symbol = @"exclamationmark.circle.fill";
        color = NSColor.systemRedColor;
    }
    NSImageView *icon = [NSImageView imageViewWithImage:[NSImage imageWithSystemSymbolName:symbol accessibilityDescription:nil]];
    icon.frame = NSMakeRect(13, y + 34, 20, 20);
    icon.contentTintColor = color;
    [list addSubview:icon];
    CGFloat width = NSWidth(list.bounds);
    NSTextField *name = label(list, row[@"title"], NSMakeRect(40, y + 34, 280, 19),
                              [NSFont systemFontOfSize:13 weight:NSFontWeightSemibold], NSColor.labelColor);
    [name sizeToFit];
    NSTextField *status = label(list, row[@"status"], NSMakeRect(NSMaxX(name.frame) + 8, y + 33, 155, 17),
                                [NSFont systemFontOfSize:12 weight:NSFontWeightMedium], NSColor.secondaryLabelColor);
    BOOL hasButton = [row[@"action"] length] && [row[@"button"] length];
    NSTextField *detail = label(list, row[@"detail"], NSMakeRect(40, y + 2, width - (hasButton ? 162 : 70), 31),
                                [NSFont systemFontOfSize:12], NSColor.secondaryLabelColor);
    if ([detail.cell cellSizeForBounds:detail.bounds].height > 19) {
        for (NSView *view in @[icon, name, status, detail]) view.frame = NSOffsetRect(view.frame, 0, 6);
    }
    if (hasButton) {
        [self addButton:row[@"button"] action:row[@"action"] to:list
                  frame:NSMakeRect(width - 116, y + 17, 96, 32) busy:busy];
    }
    if (y > 0) {
        NSBox *line = [[NSBox alloc] initWithFrame:NSMakeRect(40, y, width - 56, 1)];
        line.boxType = NSBoxSeparator;
        [list addSubview:line];
    }
}

- (void)renderRows:(NSArray<NSDictionary *> *)rows summary:(NSString *)summary busy:(BOOL)busy {
    NSWindow *window = self.window;
    CGFloat available = NSHeight((window.screen ?: NSScreen.mainScreen).visibleFrame) - 60;
    CGFloat listHeight = rows.count * RowHeight;
    CGFloat height = MIN(152 + listHeight, available);
    BOOL resized = NSHeight(window.contentView.bounds) != height;
    [window setContentSize:NSMakeSize(Width, height)];
    NSView *content = [[NSView alloc] initWithFrame:window.contentView.bounds];
    window.contentView = content;
    label(content, @"运行环境", NSMakeRect(Inset, height - 39, 260, 26),
          [NSFont systemFontOfSize:20 weight:NSFontWeightBold], NSColor.labelColor);
    label(content, summary, NSMakeRect(Inset, height - 80, Width - 2 * Inset, 36),
          [NSFont systemFontOfSize:13], NSColor.secondaryLabelColor);
    NSUInteger installable = 0;
    if (rows.count) {
        NSBox *box = [[NSBox alloc] initWithFrame:NSMakeRect(Inset, 63, Width - 2 * Inset, height - 148)];
        box.boxType = NSBoxCustom;
        box.titlePosition = NSNoTitle;
        box.cornerRadius = 10;
        box.fillColor = NSColor.controlBackgroundColor;
        box.borderColor = NSColor.separatorColor;
        [content addSubview:box];
        NSScrollView *scroll = [[NSScrollView alloc] initWithFrame:NSInsetRect(box.frame, 2, 2)];
        scroll.drawsBackground = NO;
        scroll.hasVerticalScroller = listHeight > NSHeight(scroll.bounds);
        NSView *list = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, scroll.contentSize.width, listHeight)];
        CGFloat y = listHeight;
        for (NSDictionary *row in rows) {
            y -= RowHeight;
            [self addRow:row to:list atY:y busy:busy];
            if ([row[@"installable"] boolValue]) installable++;
        }
        scroll.documentView = list;
        [content addSubview:scroll];
        [list scrollPoint:NSMakePoint(0, listHeight)];
    }
    [self addButton:@"重新检查" action:@"refresh" to:content frame:NSMakeRect(Inset - 6, 15, 94, 32) busy:busy];
    if (busy) {
        NSProgressIndicator *progress = [[NSProgressIndicator alloc] initWithFrame:NSMakeRect(119, 24, 16, 16)];
        progress.style = NSProgressIndicatorStyleSpinning;
        progress.controlSize = NSControlSizeSmall;
        [content addSubview:progress];
        [progress startAnimation:nil];
    }
    if (installable >= 2) {
        [self addButton:@"安装缺失项…" action:@"installAll" to:content
                  frame:NSMakeRect(Width - Inset - 191, 15, 110, 32) busy:busy];
    }
    NSButton *done = [NSButton buttonWithTitle:@"完成" target:window action:@selector(performClose:)];
    done.frame = NSMakeRect(Width - Inset - 76, 15, 82, 32);
    done.keyEquivalent = @"\r";
    [content addSubview:done];
    if (!window.visible || resized) [window center];
}
@end
