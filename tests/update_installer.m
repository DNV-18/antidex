#import "UpdateInstaller.m"
#include <assert.h>

// Stand in for Sparkle's controller and updater. No network or installer runs.
@interface StubController : NSObject
@property NSUInteger starts;
@property (copy) NSString *displayVersionString;
@property (strong) NSURL *fileURL;
@property SPUAppcastSigningValidationStatus signingValidationStatus;
@end
@implementation StubController
- (id)updater { return self; }
- (void)checkForUpdatesInBackground { self.starts++; }
@end

int main(void) {
    @autoreleasepool {
        NSString *domain = NSUUID.UUID.UUIDString;
        NSUserDefaults *defaults = [[NSUserDefaults alloc] initWithSuiteName:domain];
        StubController *stub = [StubController new];
        UpdateInstaller *(^make)(NSString *, NSString *) = ^(NSString *latest, NSString *error) {
            [defaults setObject:@{@"latest":latest, @"error":error} forKey:@"AntidexReleaseCheck"];
            AppUpdates *check = [[AppUpdates alloc] initWithVersion:@"1.5.6" defaults:defaults
                configuration:NSURLSessionConfiguration.ephemeralSessionConfiguration];
            UpdateInstaller *installer = [[UpdateInstaller alloc] initWithUpdates:check defaults:defaults];
            installer.controller = (id)stub;
            return installer;
        };
        [make(@"1.5.6", @"") checkCompleted];
        [make(@"1.5.7", @"offline") checkCompleted];
        assert(stub.starts == 0);
        UpdateInstaller *installer = make(@"1.5.7", @"");
        assert(installer.autoInstall);
        installer.autoInstall = NO;
        installer = make(@"1.5.7", @"");
        [installer checkCompleted];
        assert(!installer.autoInstall && stub.starts == 0);
        [installer installAvailableUpdate];
        [installer installAvailableUpdate];
        assert(stub.starts == 1 && [installer.state[@"installing"] boolValue]);
        NSString *prefix = @"https://github.com/DNV-18/antidex/releases/download/v1.5.7/";
        assert([[installer feedURLStringForUpdater:(id)stub] isEqual:[prefix stringByAppendingString:@"appcast.xml"]]);
        stub.fileURL = [NSURL URLWithString:[prefix stringByAppendingString:@"Antidex-1.5.7.dmg"]];
        stub.displayVersionString = @"1.5.7";
        BOOL (^canInstall)(void) = ^{
            NSError *error = nil;
            return [installer updater:(id)stub shouldProceedWithUpdate:(id)stub
                          updateCheck:SPUUpdateCheckUpdatesInBackground error:&error];
        };
        assert(!canInstall());
        stub.signingValidationStatus = SPUAppcastSigningValidationStatusSucceeded;
        assert(canInstall());
        stub.displayVersionString = @"1.5.8";
        assert(!canInstall());
        stub.displayVersionString = @"1.5.7";
        stub.fileURL = [NSURL URLWithString:@"https://example.org/Antidex-1.5.7.dmg"];
        assert(!canInstall());
        [installer finishWithError:nil];
        installer.autoInstall = YES;
        [installer checkCompleted];
        assert(stub.starts == 2);
        [defaults removePersistentDomainForName:domain];
    }
    return 0;
}
