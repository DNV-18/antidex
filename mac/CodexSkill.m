#import "CodexSkill.h"
#import <CommonCrypto/CommonDigest.h>
#include <sys/stat.h>
#include <unistd.h>

static NSString *const InstalledDigestKey = @"AntidexCodexUseDigest";
static NSString *const SkillDirectory = @".gemini/config/skills/codex-use";

static NSData *digest(NSData *data) {
    unsigned char bytes[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256(data.bytes, (CC_LONG)data.length, bytes);
    return [NSData dataWithBytes:bytes length:sizeof(bytes)];
}

@implementation CodexSkill {
    NSURL *_home;
    NSData *_bundled;
    NSUserDefaults *_defaults;
}

- (instancetype)initWithHome:(NSURL *)home source:(NSURL *)source defaults:(NSUserDefaults *)defaults {
    self = [super init];
    if (!self) return nil;
    _home = home;
    _fileURL = [[home URLByAppendingPathComponent:SkillDirectory isDirectory:YES] URLByAppendingPathComponent:@"SKILL.md"];
    _bundled = source ? [NSData dataWithContentsOfURL:source] : nil;
    _defaults = defaults;
    return self;
}

- (NSString *)status {
    if (!_bundled.length) return @"unavailable";
    // Never follow a link into another skill or a directory managed elsewhere.
    NSURL *directory = _home;
    struct stat entry;
    for (NSString *component in SkillDirectory.pathComponents) {
        directory = [directory URLByAppendingPathComponent:component isDirectory:YES];
        if (lstat(directory.fileSystemRepresentation, &entry)) return errno == ENOENT ? @"missing" : @"unavailable";
        if (!S_ISDIR(entry.st_mode)) return @"unavailable";
    }
    if (lstat(_fileURL.fileSystemRepresentation, &entry)) return errno == ENOENT ? @"missing" : @"unavailable";
    if (!S_ISREG(entry.st_mode)) return @"unavailable";
    if (entry.st_size > 1024 * 1024) return @"modified";
    NSData *local = [NSData dataWithContentsOfURL:_fileURL];
    if (!local) return @"unavailable";
    if ([local isEqual:_bundled]) return @"installed";
    // Only update the exact content Antidex last installed.
    return [digest(local) isEqual:[_defaults dataForKey:InstalledDigestKey]] ? @"update" : @"modified";
}

- (NSString *)install {
    NSString *status = self.status;
    if ([status isEqual:@"installed"]) return nil;
    BOOL missing = [status isEqual:@"missing"];
    if (!missing && ![status isEqual:@"update"]) return @"无法安全写入，已保留本机文件。";
    NSURL *folder = _fileURL.URLByDeletingLastPathComponent;
    NSError *error = nil;
    if (missing && ![NSFileManager.defaultManager createDirectoryAtURL:folder withIntermediateDirectories:YES
                                                           attributes:nil error:&error]) return error.localizedDescription;
    NSDataWritingOptions options = missing ? NSDataWritingWithoutOverwriting : NSDataWritingAtomic;
    if (![_bundled writeToURL:_fileURL options:options error:&error]) return error.localizedDescription;
    [_defaults setObject:digest(_bundled) forKey:InstalledDigestKey];
    return nil;
}

- (NSString *)uninstall {
    NSString *status = self.status;
    if (![status isEqual:@"installed"] && ![status isEqual:@"update"]) return @"文件已变更，未执行卸载。";
    if (unlink(_fileURL.fileSystemRepresentation)) return @"无法卸载，请检查文件权限。";
    // rmdir leaves the folder alone if the user added other files.
    rmdir(_fileURL.URLByDeletingLastPathComponent.fileSystemRepresentation);
    [_defaults removeObjectForKey:InstalledDigestKey];
    return nil;
}
@end
