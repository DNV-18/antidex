#import <Foundation/Foundation.h>

@class AppUpdates;

@interface UpdateInstaller : NSObject
@property (nonatomic, copy) void (^onChange)(void);
@property (nonatomic, copy) BOOL (^canRestart)(void);
@property (nonatomic, readonly, copy) NSDictionary *state;
@property (nonatomic) BOOL autoInstall;
- (instancetype)initWithUpdates:(AppUpdates *)updates defaults:(NSUserDefaults *)defaults;
- (void)checkCompleted;
- (void)installAvailableUpdate;
@end
