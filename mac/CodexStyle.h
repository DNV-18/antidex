#import <Foundation/Foundation.h>

@interface CodexStyle : NSObject
@property (nonatomic, readonly) NSDictionary *state;
- (instancetype)initWithDirectory:(NSURL *)directory source:(NSURL *)source defaults:(NSUserDefaults *)defaults;
- (NSString *)installAtPath:(NSString *)path;
- (NSString *)uninstallAtPath:(NSString *)path;
@end
