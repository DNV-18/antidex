#import "AppUpdates.h"

static NSString *const CacheKey = @"AntidexReleaseCheck";
static const NSTimeInterval CheckInterval = 24 * 60 * 60;

static BOOL validVersion(NSString *version) {
    return [version isKindOfClass:NSString.class] && version.length <= 32 &&
        [version rangeOfString:@"\\A[0-9]+\\.[0-9]+\\.[0-9]+\\z" options:NSRegularExpressionSearch].location == 0;
}

static NSString *releaseVersion(NSData *body) {
    id release = body ? [NSJSONSerialization JSONObjectWithData:body options:0 error:nil] : nil;
    if (![release isKindOfClass:NSDictionary.class] || ![release[@"draft"] isEqual:@NO] ||
        ![release[@"prerelease"] isEqual:@NO]) return nil;
    NSString *tag = release[@"tag_name"];
    if (![tag isKindOfClass:NSString.class] || ![tag hasPrefix:@"v"]) return nil;
    NSString *version = [tag substringFromIndex:1];
    return validVersion(version) ? version : nil;
}

@interface AppUpdates ()
@property (strong) NSUserDefaults *defaults;
@property (strong) NSURLSession *session;
@property (strong) NSURLSessionDataTask *request;
@property (strong) NSTimer *timer;
@property (copy) NSString *latest;
@property (copy) NSString *error;
@property NSTimeInterval checkedAt, attemptedAt;
@end

@implementation AppUpdates
- (instancetype)initWithVersion:(NSString *)version defaults:(NSUserDefaults *)defaults
                 configuration:(NSURLSessionConfiguration *)configuration {
    self = [super init];
    if (!self) return nil;
    _current = [version copy];
    _defaults = defaults;
    _session = [NSURLSession sessionWithConfiguration:configuration];
    NSDictionary *cache = [defaults dictionaryForKey:CacheKey];
    _latest = validVersion(cache[@"latest"]) ? cache[@"latest"] : @"";
    _checkedAt = [cache[@"checkedAt"] doubleValue];
    _attemptedAt = [cache[@"attemptedAt"] doubleValue];
    _error = cache[@"error"] ?: @"";
    return self;
}

- (NSURL *)releaseURL {
    if (!self.latest.length || [self.latest compare:self.current options:NSNumericSearch] != NSOrderedDescending) return nil;
    // Never open an arbitrary URL from the API response or the web view.
    return [NSURL URLWithString:[@"https://github.com/DNV-18/antidex/releases/tag/v" stringByAppendingString:self.latest]];
}

- (NSDictionary *)state {
    return @{@"current": self.current, @"latest": self.latest, @"available": @(self.releaseURL != nil),
             @"checking": @(self.request != nil), @"checkedAt": @(self.checkedAt), @"error": self.error};
}

- (void)start {
    [self.timer invalidate];
    NSTimeInterval elapsed = NSDate.date.timeIntervalSince1970 - self.attemptedAt;
    if (elapsed < 0 || elapsed >= CheckInterval) {
        [self check];
        return;
    }
    __weak AppUpdates *owner = self;
    self.timer = [NSTimer scheduledTimerWithTimeInterval:CheckInterval - elapsed repeats:NO block:^(NSTimer * __unused timer) {
        [owner check];
    }];
}

- (void)check {
    if (self.request) return;
    [self.timer invalidate];
    NSURL *url = [NSURL URLWithString:@"https://api.github.com/repos/DNV-18/antidex/releases/latest"];
    NSMutableURLRequest *query = [NSMutableURLRequest requestWithURL:url
        cachePolicy:NSURLRequestReloadIgnoringLocalCacheData timeoutInterval:12];
    [query setValue:@"Antidex" forHTTPHeaderField:@"User-Agent"];
    [query setValue:@"application/vnd.github+json" forHTTPHeaderField:@"Accept"];
    __weak AppUpdates *owner = self;
    self.request = [self.session dataTaskWithRequest:query completionHandler:^(NSData *body, NSURLResponse *response, NSError *error) {
        NSInteger status = [response isKindOfClass:NSHTTPURLResponse.class] ? ((NSHTTPURLResponse *)response).statusCode : 0;
        NSString *version = !error && status == 200 ? releaseVersion(body) : nil;
        dispatch_async(dispatch_get_main_queue(), ^{
            [owner finishCheck:version status:status];
        });
    }];
    [self.request resume];
    if (self.onChange) self.onChange();
}

- (void)finishCheck:(NSString *)version status:(NSInteger)status {
    if (!self.request) return;
    self.request = nil;
    self.attemptedAt = NSDate.date.timeIntervalSince1970;
    if (version) {
        self.latest = version;
        self.checkedAt = self.attemptedAt;
        self.error = @"";
    } else {
        self.error = status == 403 || status == 429 ? @"GitHub 限制了请求，请稍后重试。" :
                     status == 200 ? @"无法识别 GitHub 发布版本。" : @"无法从 GitHub 获取版本，请稍后重试。";
    }
    [self.defaults setObject:@{@"latest": self.latest, @"checkedAt": @(self.checkedAt),
                              @"attemptedAt": @(self.attemptedAt), @"error": self.error} forKey:CacheKey];
    [self start];
    if (self.onChange) self.onChange();
}

- (void)stop {
    [self.timer invalidate];
    [self.session invalidateAndCancel];
    self.request = nil;
}
@end
