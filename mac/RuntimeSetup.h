#import <AppKit/AppKit.h>

@interface RuntimeSetup : NSObject
@property (nonatomic, copy) void (^onChange)(void);
@property (nonatomic, readonly, copy) NSString *pythonPath;
@property (nonatomic, readonly, copy) NSString *notice;
@property (nonatomic, readonly) BOOL busy;
@property (nonatomic, readonly) NSWindow *window;
+ (NSMutableDictionary *)serviceEnvironment;
- (void)start;
- (void)show;
- (void)refresh;
- (void)refreshAfterInstaller;
@end
