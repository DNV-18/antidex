// Compile with -Imac -fobjc-arc -framework Foundation tests/app_updates.m mac/AppUpdates.m.
#import "AppUpdates.h"
#include <assert.h>

static NSInteger requests, status = 200;
static NSString *destination;

@interface StubGitHub : NSURLProtocol
@end
@implementation StubGitHub
+ (BOOL)canInitWithRequest:(NSURLRequest *)request { return YES; }
+ (NSURLRequest *)canonicalRequestForRequest:(NSURLRequest *)request { return request; }
- (void)startLoading {
    requests++;
    assert([self.request.URL.absoluteString isEqual:@"https://github.com/DNV-18/antidex/releases/latest"]);
    assert([self.request.HTTPMethod isEqual:@"HEAD"]);
    assert(!self.request.HTTPBody && ![self.request valueForHTTPHeaderField:@"Authorization"]);
    NSHTTPURLResponse *response = [[NSHTTPURLResponse alloc] initWithURL:[NSURL URLWithString:destination]
        statusCode:status HTTPVersion:@"HTTP/1.1" headerFields:nil];
    [self.client URLProtocol:self didReceiveResponse:response cacheStoragePolicy:NSURLCacheStorageNotAllowed];
    [self.client URLProtocolDidFinishLoading:self];
}
- (void)stopLoading {}
@end

static void waitForCheck(AppUpdates *updates) {
    NSDate *until = [NSDate dateWithTimeIntervalSinceNow:3];
    while ([updates.state[@"checking"] boolValue] && until.timeIntervalSinceNow > 0)
        [NSRunLoop.currentRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.01]];
    assert(![updates.state[@"checking"] boolValue]);
}

int main(void) {
    @autoreleasepool {
        NSString *domain = NSUUID.UUID.UUIDString;
        NSUserDefaults *defaults = [[NSUserDefaults alloc] initWithSuiteName:domain];
        NSURLSessionConfiguration *config = NSURLSessionConfiguration.ephemeralSessionConfiguration;
        config.protocolClasses = @[StubGitHub.class];
        AppUpdates *updates = [[AppUpdates alloc] initWithVersion:@"1.9.0" defaults:defaults configuration:config];
        destination = @"https://github.com/DNV-18/antidex/releases/tag/v1.9.0";
        [updates start];
        [updates check];
        waitForCheck(updates);
        assert(requests == 1 && !updates.releaseURL && [updates.state[@"latest"] isEqual:@"1.9.0"]);
        [updates stop];

        updates = [[AppUpdates alloc] initWithVersion:@"1.9.0" defaults:defaults configuration:config];
        [updates start];
        assert(![updates.state[@"checking"] boolValue] && [updates.state[@"checkedAt"] doubleValue] > 0);
        destination = @"https://github.com/DNV-18/antidex/releases/tag/v1.10.0";
        [updates check];
        waitForCheck(updates);
        assert(requests == 2 && [updates.state[@"available"] boolValue]);
        assert([updates.releaseURL.absoluteString isEqual:@"https://github.com/DNV-18/antidex/releases/tag/v1.10.0"]);
        NSNumber *checked = updates.state[@"checkedAt"];
        status = 429;
        [updates check];
        waitForCheck(updates);
        assert([updates.state[@"error"] length] && [updates.state[@"checkedAt"] isEqual:checked] && updates.releaseURL);
        status = 200;
        for (NSString *bad in @[
            @"https://example.org/DNV-18/antidex/releases/tag/v3.0.0",
            @"https://github.com/other/antidex/releases/tag/v3.0.0",
            @"https://github.com/DNV-18/antidex/releases/tag/v3.0.0-beta",
            @"https://github.com/DNV-18/antidex/releases/tag/v3.0.0/other",
            @"https://github.com/DNV-18/antidex/releases/latest"]) {
            destination = bad;
            [updates check];
            waitForCheck(updates);
            assert([updates.state[@"error"] length] && [updates.state[@"latest"] isEqual:@"1.10.0"]);
        }
        [updates stop];

        NSMutableDictionary *cache = [[defaults dictionaryForKey:@"AntidexReleaseCheck"] mutableCopy];
        cache[@"attemptedAt"] = @(NSDate.date.timeIntervalSince1970 - 86401);
        [defaults setObject:cache forKey:@"AntidexReleaseCheck"];
        updates = [[AppUpdates alloc] initWithVersion:@"2.0.0" defaults:defaults configuration:config];
        assert(!updates.releaseURL);
        destination = @"https://github.com/DNV-18/antidex/releases/tag/v1.11.0";
        [updates start];
        waitForCheck(updates);
        assert([updates.state[@"latest"] isEqual:@"1.11.0"] && !updates.releaseURL && ![updates.state[@"error"] length]);
        [updates stop];
        [defaults removePersistentDomainForName:domain];
        NSLog(@"App update checks passed");
    }
}
