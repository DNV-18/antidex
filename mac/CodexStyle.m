#import "CodexStyle.h"
#include <sys/stat.h>

static NSString *const Start = @"<!-- antidex:communication-style:start -->";
static NSString *const End = @"<!-- antidex:communication-style:end -->";
static NSString *const InstalledBlockKey = @"AntidexInstalledCommunicationStyle";

@interface StyleDocument : NSObject
@property (strong) NSURL *url;
@property (strong) NSData *original;
@property (copy) NSString *text;
@property (copy) NSString *status;
@property NSRange block;
@end

@implementation StyleDocument
@end

@implementation CodexStyle {
    NSURL *_directory;
    NSString *_content;
    NSString *_block;
    NSUserDefaults *_defaults;
}

- (instancetype)initWithDirectory:(NSURL *)directory source:(NSURL *)source defaults:(NSUserDefaults *)defaults {
    self = [super init];
    if (!self) return nil;
    _directory = directory;
    _defaults = defaults;
    NSString *text = source ? [NSString stringWithContentsOfURL:source encoding:NSUTF8StringEncoding error:nil] : nil;
    _content = [text stringByTrimmingCharactersInSet:NSCharacterSet.newlineCharacterSet];
    _block = [NSString stringWithFormat:@"%@\n\n%@\n\n%@", Start, _content, End];
    return self;
}

- (StyleDocument *)document {
    StyleDocument *document = [StyleDocument new];
    document.status = @"unavailable";
    document.url = [_directory URLByAppendingPathComponent:@"AGENTS.md"];
    if (!_content.length || !_directory.isFileURL) return document;
    struct stat entry;
    if (lstat(_directory.fileSystemRepresentation, &entry) == 0) {
        if (!S_ISDIR(entry.st_mode)) return document;
    } else if (errno != ENOENT) return document;
    for (NSString *name in @[@"AGENTS.override.md", @"AGENTS.md"]) {
        document.url = [_directory URLByAppendingPathComponent:name];
        if (lstat(document.url.fileSystemRepresentation, &entry)) {
            if (errno != ENOENT) return document;
            continue;
        }
        if (!S_ISREG(entry.st_mode) || entry.st_nlink != 1 || entry.st_size > 1024 * 1024) return document;
        NSData *data = [NSData dataWithContentsOfURL:document.url];
        if (!data) return document;
        NSString *text = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
        if (!text) return document;
        if ([name isEqual:@"AGENTS.override.md"] &&
            ![text stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet].length) continue;
        if (data.length >= 3 && !memcmp(data.bytes, "\xef\xbb\xbf", 3)) text = [@"\uFEFF" stringByAppendingString:text];
        document.original = data;
        document.text = text;
        break;
    }
    NSString *text = document.text ?: @"";
    NSRange start = [text rangeOfString:Start];
    NSRange end = [text rangeOfString:End];
    if (start.location == NSNotFound && ![text containsString:@"antidex:communication-style"] &&
        ![text containsString:@"沟通与方案讨论风格"]) {
        document.status = @"missing";
        return document;
    }
    document.status = @"modified";
    if (start.location == NSNotFound || end.location == NSNotFound || end.location < NSMaxRange(start)) return document;
    if ((start.location && [text characterAtIndex:start.location - 1] != '\n') ||
        (NSMaxRange(end) < text.length && ![NSCharacterSet.newlineCharacterSet characterIsMember:[text characterAtIndex:NSMaxRange(end)]]))
        return document;
    NSRange range = NSMakeRange(start.location, NSMaxRange(end) - start.location);
    NSString *outside = [text stringByReplacingCharactersInRange:range withString:@""];
    if ([outside containsString:@"antidex:communication-style"]) return document;
    NSString *block = [[text substringWithRange:range] stringByReplacingOccurrencesOfString:@"\r\n" withString:@"\n"];
    if ([block isEqual:_block]) document.status = @"installed";
    else if ([block isEqual:[_defaults stringForKey:InstalledBlockKey]]) document.status = @"update";
    document.block = range;
    return document;
}

- (NSDictionary *)state {
    StyleDocument *document = self.document;
    return @{@"status":document.status, @"path":document.url.path ?: @"", @"content":_content ?: @""};
}

- (NSString *)installAtPath:(NSString *)path {
    return [self changeAtPath:path remove:NO];
}

- (NSString *)uninstallAtPath:(NSString *)path {
    return [self changeAtPath:path remove:YES];
}

- (NSString *)changeAtPath:(NSString *)path remove:(BOOL)remove {
    StyleDocument *document = self.document;
    if (![document.url.path isEqual:path]) return @"指令文件位置已变更，请核对后重试。";
    BOOL installed = [document.status isEqual:@"installed"];
    BOOL missing = [document.status isEqual:@"missing"];
    if (installed && !remove) return nil;
    if (![document.status isEqual:@"update"] && !(remove ? installed : missing))
        return @"无法安全修改，已保留本机文件。";
    NSString *text = document.text ?: @"";
    NSString *newline = [text containsString:@"\r\n"] ? @"\r\n" : @"\n";
    NSString *block = [_block stringByReplacingOccurrencesOfString:@"\n" withString:newline];
    NSString *result;
    if (missing) {
        result = [NSString stringWithFormat:@"%@%@%@%@", text, text.length ? newline : @"", block, newline];
    } else if (remove) {
        NSString *before = [text substringToIndex:document.block.location];
        NSString *after = [text substringFromIndex:NSMaxRange(document.block)];
        if ([after hasPrefix:newline]) after = [after substringFromIndex:newline.length];
        if ([before hasSuffix:newline] && (!after.length || [before hasSuffix:[newline stringByAppendingString:newline]]))
            before = [before substringToIndex:before.length - newline.length];
        result = [before stringByAppendingString:after];
    } else {
        result = [text stringByReplacingCharactersInRange:document.block withString:block];
    }
    NSError *error = nil;
    if (!document.original && ![NSFileManager.defaultManager createDirectoryAtURL:_directory
        withIntermediateDirectories:YES attributes:@{NSFilePosixPermissions:@0700} error:&error]) return error.localizedDescription;
    StyleDocument *current = self.document;
    if (![current.url isEqual:document.url] || ![current.status isEqual:document.status] ||
        (document.original != current.original && ![document.original isEqual:current.original]))
        return @"指令文件已变更，请重新检查。";
    NSData *bytes = [result dataUsingEncoding:NSUTF8StringEncoding];
    NSDataWritingOptions options = document.original ? NSDataWritingAtomic : NSDataWritingWithoutOverwriting;
    if (![bytes writeToURL:document.url options:options error:&error]) return error.localizedDescription;
    if (!remove) [_defaults setObject:_block forKey:InstalledBlockKey];
    return nil;
}
@end
