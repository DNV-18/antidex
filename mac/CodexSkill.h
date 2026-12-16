#import <Foundation/Foundation.h>

@interface CodexSkill : NSObject
@property (nonatomic, readonly) NSURL *fileURL;
@property (nonatomic, readonly) NSString *status;
- (instancetype)initWithHome:(NSURL *)home source:(NSURL *)source defaults:(NSUserDefaults *)defaults;
// Return a message on failure. The UI re-reads status after every action.
- (NSString *)install;
- (NSString *)uninstall;
@end
