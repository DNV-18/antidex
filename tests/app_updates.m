// Compile with -Imac -fobjc-arc -framework Foundation tests/app_updates.m mac/AppUpdates.m.
#import "AppUpdates.h"
#include <assert.h>

static NSInteger requests, status = 200;
static NSDictionary *release;

@interface StubGitHub : NSURLProtocol
@end
@implementation StubGitHub
+ (BOOL)canInitWithRequest:(NSURLRequest *)request { return YES; }
+ (NSURLRequest *)canonicalRequestForRequest:(NSURLRequest *)request { return request; }
- (void)startLoading {
    requests++;
    assert([self.request.URL.absoluteString isEqual:@"https://api.github.com/repos/DNV-18/antidex/releases/latest"]);
    assert(!self.request.HTTPBody && ![self.request valueForHTTPHeaderField:@"Authorization"]);
    NSHTTPURLResponse *response = [[NSHTTPURLResponse alloc] initWithURL:self.request.URL
        statusCode:status HTTPVersion:@"HTTP/1.1" headerFields:nil];
    [self.client URLProtocol:self didReceiveResponse:response cacheStoragePolicy:NSURLCacheStorageNotAllowed];
    [self.client URLProtocol:self didLoadData:[NSJSONSerialization dataWithJSONObject:release options:0 error:nil]];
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
        release = @{@"tag_name":@"v1.9.0", @"draft":@NO, @"prerelease":@NO};
        [updates start];
        [updates check];
        waitForCheck(updates);
        assert(requests == 1 && !updates.releaseURL && [updates.state[@"latest"] isEqual:@"1.9.0"]);
        [updates stop];

        updates = [[AppUpdates alloc] initWithVersion:@"1.9.0" defaults:defaults configuration:config];
        [updates start];
        assert(![updates.state[@"checking"] boolValue] && [updates.state[@"checkedAt"] doubleValue] > 0);
        release = @{@"tag_name":@"v1.10.0", @"draft":@NO, @"prerelease":@NO, @"html_url":@"https://example.org"};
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
        for (NSDictionary *bad in @[
            @{@"tag_name":@"v3.0.0", @"draft":@YES, @"prerelease":@NO},
            @{@"tag_name":@"v3.0.0", @"draft":@NO, @"prerelease":@YES},
            @{@"tag_name":@"v3.0.0/../other", @"draft":@NO, @"prerelease":@NO}, @{}]) {
            release = bad;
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
        release = @{@"tag_name":@"v1.11.0", @"draft":@NO, @"prerelease":@NO};
        [updates start];
        waitForCheck(updates);
        assert([updates.state[@"latest"] isEqual:@"1.11.0"] && !updates.releaseURL && ![updates.state[@"error"] length]);
        [updates stop];
        [defaults removePersistentDomainForName:domain];
        NSLog(@"App update checks passed");
    }
}
