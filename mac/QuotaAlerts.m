#import "QuotaAlerts.h"
#import <UserNotifications/UserNotifications.h>

static NSString *const NotifiedUntil = @"AntidexQuotaNotifiedUntil";
static NSString *const PendingRecovery = @"AntidexQuotaPendingRecovery";

static NSArray<NSDictionary *> *noticeRows(NSDictionary *status, NSDictionary *sent, NSDictionary *pending, NSTimeInterval now) {
    if (![status[@"quota_alerts"] boolValue]) return @[];
    NSMutableArray *rows = [NSMutableArray array];
    for (NSDictionary *row in status[@"alerts"]) {
        NSNumber *left = row[@"remaining_percent"], *sample = row[@"ts"], *reset = row[@"reset_at"];
        if (![left isKindOfClass:NSNumber.class] || left.doubleValue < 0 || left.doubleValue > 100 ||
            ![sample isKindOfClass:NSNumber.class] || sample.doubleValue > now || sample.doubleValue < now - 86400) continue;
        NSString *legacy = [NSString stringWithFormat:@"%@/%@", row[@"provider"], row[@"id"]];
        NSString *key = [row[@"window_key"] isKindOfClass:NSString.class] ? row[@"window_key"] : legacy;
        NSNumber *threshold = row[@"threshold"] ?: status[@"quota_threshold"];
        BOOL recovered = left.doubleValue > threshold.doubleValue;
        if (recovered) {
            // Changing a threshold or just crossing the reset time isn't evidence of recovery.
            NSDictionary *low = pending[key];
            if (![status[@"quota_recovery"] boolValue] || !low || sample.doubleValue <= [low[@"ts"] doubleValue] ||
                left.doubleValue <= [low[@"threshold"] doubleValue] || now > [low[@"reset_at"] doubleValue] + 86400) continue;
        } else {
            if (![reset isKindOfClass:NSNumber.class] || reset.doubleValue <= now || [sent[key] doubleValue] > now) continue;
            // Honor notices saved by older versions, provided the slot still has the same reset.
            if ([sent[legacy] doubleValue] > now && fabs([sent[legacy] doubleValue] - reset.doubleValue) <= 60) continue;
        }
        [rows addObject:@{@"key": key, @"row": row, @"recovered": @(recovered), @"threshold": threshold}];
    }
    return rows;
}

@interface QuotaAlerts ()
@property BOOL submitting;
@property NSTimeInterval retryAfter;
@end

@implementation QuotaAlerts
- (void)requestPermission:(void (^)(BOOL, NSString *))completion {
    // Only called by the settings switch. Background monitoring never prompts.
    [[UNUserNotificationCenter currentNotificationCenter]
        requestAuthorizationWithOptions:UNAuthorizationOptionAlert
        completionHandler:^(BOOL granted, NSError *error) {
            dispatch_async(dispatch_get_main_queue(), ^{
                if (granted) self.retryAfter = 0;
                NSString *message = granted ? @"" : @"请在系统设置的「通知」中允许 Antidex 发送提醒。";
                completion(granted, error.localizedDescription ?: message);
            });
        }];
}

- (void)observeStatus:(NSDictionary *)status {
    if (self.submitting) return;
    NSUserDefaults *defaults = NSUserDefaults.standardUserDefaults;
    BOOL recovery = [status[@"quota_alerts"] boolValue] && [status[@"quota_recovery"] boolValue];
    if (!recovery && [defaults objectForKey:PendingRecovery]) [defaults removeObjectForKey:PendingRecovery];
    if (![status[@"quota_alerts"] boolValue]) return;
    NSDictionary *sent = [defaults dictionaryForKey:NotifiedUntil] ?: @{};
    NSDictionary *pending = [defaults dictionaryForKey:PendingRecovery] ?: @{};
    NSTimeInterval now = NSDate.date.timeIntervalSince1970;
    if (now < self.retryAfter) return;
    NSArray *rows = noticeRows(status, sent, pending, now);
    if (!rows.count) return;
    NSDateFormatter *clock = [NSDateFormatter new];
    clock.dateFormat = @"M/d HH:mm";
    NSMutableArray *lines = [NSMutableArray array];
    for (NSDictionary *notice in rows) {
        NSDictionary *row = notice[@"row"];
        NSString *provider = [row[@"provider"] isEqual:@"codex"] ? @"Codex" : @"Antigravity";
        NSString *name = row[@"label"] ?: @"";
        NSString *label = [row[@"window_key"] isKindOfClass:NSString.class] || [name hasPrefix:provider]
                        ? name : [NSString stringWithFormat:@"%@ · %@", provider, name];
        NSString *value = [NSNumberFormatter localizedStringFromNumber:row[@"remaining_percent"] numberStyle:NSNumberFormatterDecimalStyle];
        if ([notice[@"recovered"] boolValue]) {
            [lines addObject:[NSString stringWithFormat:@"%@ 已恢复至 %@%%", label, value]];
        } else {
            NSDate *date = [NSDate dateWithTimeIntervalSince1970:[row[@"reset_at"] doubleValue]];
            [lines addObject:[NSString stringWithFormat:@"%@ 剩余 %@%% · %@ 重置", label, value, [clock stringFromDate:date]]];
        }
    }
    UNMutableNotificationContent *content = [[UNMutableNotificationContent alloc] init];
    content.title = @"额度提醒";
    content.body = [lines componentsJoinedByString:@"\n"];
    UNNotificationRequest *request = [UNNotificationRequest requestWithIdentifier:NSUUID.UUID.UUIDString
                                                                         content:content trigger:nil];
    self.submitting = YES;
    [UNUserNotificationCenter.currentNotificationCenter addNotificationRequest:request withCompletionHandler:^(NSError *error) {
        dispatch_async(dispatch_get_main_queue(), ^{
            self.submitting = NO;
            if (error) {
                self.retryAfter = now + 3600;
                return;
            }
            NSMutableDictionary *updated = [NSMutableDictionary dictionary];
            for (NSString *key in sent) {
                if ([sent[key] doubleValue] > now) updated[key] = sent[key];
            }
            NSMutableDictionary *waiting = [pending mutableCopy];
            for (NSDictionary *notice in rows) {
                NSString *key = notice[@"key"];
                NSDictionary *row = notice[@"row"];
                if ([notice[@"recovered"] boolValue]) {
                    [waiting removeObjectForKey:key];
                } else {
                    updated[key] = row[@"reset_at"];
                    if (recovery) waiting[key] = @{@"ts": row[@"ts"], @"threshold": notice[@"threshold"],
                                                    @"reset_at": row[@"reset_at"]};
                }
            }
            [defaults setObject:updated forKey:NotifiedUntil];
            if (recovery) [defaults setObject:waiting forKey:PendingRecovery];
        });
    }];
}
@end
