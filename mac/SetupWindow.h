#import <AppKit/AppKit.h>

@interface SetupWindow : NSWindowController
@property (nonatomic, copy) void (^onAction)(NSString *action);
- (void)renderRows:(NSArray<NSDictionary *> *)rows summary:(NSString *)summary busy:(BOOL)busy;
@end
