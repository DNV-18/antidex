#import "UpdateInstaller.h"
#import "AppUpdates.h"
#import <Sparkle/Sparkle.h>

static NSString *const AutoInstallKey = @"AntidexAutoInstall";

@interface UpdateInstaller () <SPUUpdaterDelegate>
@property (strong) AppUpdates *updates;
@property (strong) NSUserDefaults *defaults;
@property (strong) SPUStandardUpdaterController *controller;
@property (copy) NSString *target;
@property (copy) NSString *installError;
@property (copy) void (^restart)(void);
@end

@implementation UpdateInstaller
- (instancetype)initWithUpdates:(AppUpdates *)updates defaults:(NSUserDefaults *)defaults {
    self = [super init];
    if (!self) return nil;
    _updates = updates;
    _defaults = defaults;
    [_defaults registerDefaults:@{AutoInstallKey: @YES}];
    return self;
}

- (BOOL)autoInstall { return [self.defaults boolForKey:AutoInstallKey]; }

- (void)setAutoInstall:(BOOL)enabled {
    if (self.target) return;
    [self.defaults setBool:enabled forKey:AutoInstallKey];
    if (enabled) [self checkCompleted];
    if (self.onChange) self.onChange();
}

- (NSDictionary *)state {
    NSMutableDictionary *state = self.updates.state.mutableCopy;
    if (self.target) state[@"latest"] = self.target;
    state[@"autoInstall"] = @(self.autoInstall);
    state[@"installing"] = @(self.target != nil);
    state[@"ready"] = @(self.restart != nil);
    state[@"installError"] = self.installError ?: @"";
    return state;
}

- (void)checkCompleted {
    NSDictionary *check = self.updates.state;
    if (self.target || [check[@"checking"] boolValue] || [check[@"error"] length]) return;
    self.installError = nil;
    if (self.autoInstall && [check[@"available"] boolValue]) [self installAvailableUpdate];
}

- (void)installAvailableUpdate {
    // Only AppUpdates can select a target, after validating the GitHub tag.
    if (self.target || !self.updates.releaseURL) return;
    self.target = self.updates.state[@"latest"];
    self.installError = nil;
    if (!self.controller) {
        self.controller = [[SPUStandardUpdaterController alloc] initWithStartingUpdater:NO
            updaterDelegate:self userDriverDelegate:nil];
        NSError *error = nil;
        if (![self.controller.updater startUpdater:&error]) {
            self.controller = nil;
            [self finishWithError:error];
            return;
        }
    }
    // Sparkle's scheduler is disabled. Only a confirmed release or an explicit
    // install request gets here, including when automatic installation is off.
    [self.controller.updater checkForUpdatesInBackground];
    if (self.onChange) self.onChange();
}

- (NSString *)downloadPrefix {
    return [NSString stringWithFormat:@"https://github.com/DNV-18/antidex/releases/download/v%@/", self.target];
}

- (NSString *)feedURLStringForUpdater:(SPUUpdater *)updater {
    return self.target ? [self.downloadPrefix stringByAppendingString:@"appcast.xml"] : nil;
}

- (BOOL)updater:(SPUUpdater *)updater shouldProceedWithUpdate:(SUAppcastItem *)item
    updateCheck:(SPUUpdateCheck)check error:(NSError **)error {
    NSString *expected = [self.downloadPrefix stringByAppendingFormat:@"Antidex-%@.dmg", self.target];
    if (item.signingValidationStatus == SPUAppcastSigningValidationStatusSucceeded &&
        [self.target isEqual:item.displayVersionString] && [item.fileURL.absoluteString isEqual:expected]) return YES;
    if (error) *error = [NSError errorWithDomain:NSURLErrorDomain code:NSURLErrorBadServerResponse
        userInfo:@{NSLocalizedDescriptionKey: @"更新清单与 GitHub 发布版本不符。"}];
    return NO;
}

- (BOOL)updater:(SPUUpdater *)updater willInstallUpdateOnQuit:(SUAppcastItem *)item
    immediateInstallationBlock:(void (^)(void))install {
    self.restart = install;
    if (self.onChange) self.onChange();
    [self performSelector:@selector(restartWhenIdle) withObject:nil afterDelay:1];
    return YES;
}

- (void)restartWhenIdle {
    if (!self.restart) return;
    if (self.canRestart && !self.canRestart()) {
        [self performSelector:@selector(restartWhenIdle) withObject:nil afterDelay:2];
        return;
    }
    self.restart();
}

- (void)finishWithError:(NSError *)error {
    if (error) NSLog(@"Antidex update failed: %@", error);
    [NSObject cancelPreviousPerformRequestsWithTarget:self selector:@selector(restartWhenIdle) object:nil];
    self.restart = nil;
    self.target = nil;
    self.installError = error ? @"更新失败，请重新检查或前往 GitHub 下载。" : nil;
    if (self.onChange) self.onChange();
}

- (void)updater:(SPUUpdater *)updater didFinishUpdateCycleForUpdateCheck:(SPUUpdateCheck)check error:(NSError *)error {
    [self finishWithError:error];
}
@end
