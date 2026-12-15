#import <Foundation/Foundation.h>

@interface AppUpdates : NSObject
@property (nonatomic, readonly, copy) NSString *current;
@property (nonatomic, readonly, copy) NSDictionary *state;
@property (nonatomic, readonly) NSURL *releaseURL;
@property (nonatomic, copy) void (^onChange)(void);
- (instancetype)initWithVersion:(NSString *)version defaults:(NSUserDefaults *)defaults
                 configuration:(NSURLSessionConfiguration *)configuration;
- (void)start;
- (void)check;
- (void)stop;
@end
