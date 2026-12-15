#import <Foundation/Foundation.h>

@interface QuotaAlerts : NSObject
- (void)observeStatus:(NSDictionary *)status;
- (void)requestPermission:(void (^)(BOOL granted, NSString *message))completion;
@end
